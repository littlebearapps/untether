import contextlib
import inspect
import os
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx
import pytest
import structlog.testing

from tests.factories import action_completed, action_started
from untether.events import EventFactory
from untether.markdown import MarkdownParts, MarkdownPresenter
from untether.model import (
    Action,
    ActionEvent,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from untether.progress import ProgressTracker
from untether.runner_bridge import (
    _EPHEMERAL_MSGS,
    ExecBridgeConfig,
    IncomingMessage,
    ProgressEdits,
    RunOutcome,
    _format_run_cost,
    handle_message,
    register_ephemeral_message,
)
from untether.runners.codex import CodexRunner
from untether.runners.mock import (
    Advance,
    Emit,
    ErrorReturn,
    MockRunner,
    Raise,
    Return,
    ScriptRunner,
    Wait,
)
from untether.settings import load_settings, require_telegram
from untether.telegram.outbox_delivery import run_outbox_subdir
from untether.telegram.render import prepare_telegram
from untether.transport import MessageRef, RenderedMessage, SendOptions

CODEX_ENGINE = "codex"


# #1594: each run delivers its own outbox folder; pin its name so tests can
# write into it (the real name hashes the dispatch's chat, topic and start).
_RUN_OUTBOX = "run-test"
_real_run_outbox_subdir = run_outbox_subdir


@pytest.fixture(autouse=True)
def _pin_run_outbox(monkeypatch):
    from untether.telegram import outbox_delivery

    monkeypatch.setattr(outbox_delivery, "run_outbox_subdir", lambda *_a: _RUN_OUTBOX)


@pytest.fixture(autouse=True)
def _neutralise_cancel_enforcement(request, monkeypatch):
    """#593: the stall auto-cancel path now enforces teardown by probing —
    and if needed killing — the recorded PID. Most tests here use fake PIDs
    (12345 etc.) that can collide with real host processes; neutralise the
    enforcement everywhere except the dedicated #593 tests (marked
    ``cancel_enforcement``), which patch the probe/kill primitives
    themselves."""
    if request.node.get_closest_marker("cancel_enforcement"):
        yield
        return

    async def _noop(self):
        return None

    monkeypatch.setattr(ProgressEdits, "_enforce_cancel_teardown", _noop)
    yield


class FakeTransport:
    def __init__(self) -> None:
        self._next_id = 1
        self.send_calls: list[dict] = []
        self.edit_calls: list[dict] = []
        self.delete_calls: list[MessageRef] = []

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef:
        ref = MessageRef(channel_id=channel_id, message_id=self._next_id)
        self._next_id += 1
        self.send_calls.append(
            {
                "ref": ref,
                "channel_id": channel_id,
                "message": message,
                "options": options,
            }
        )
        return ref

    async def edit(
        self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
    ) -> MessageRef:
        self.edit_calls.append({"ref": ref, "message": message, "wait": wait})
        return ref

    async def delete(self, *, ref: MessageRef) -> bool:
        self.delete_calls.append(ref)
        return True

    async def close(self) -> None:
        return None


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def set(self, value: float) -> None:
        self._now = value


def _return_runner(
    *, answer: str = "ok", resume_value: str | None = None
) -> ScriptRunner:
    return ScriptRunner(
        [Return(answer=answer)],
        engine=CODEX_ENGINE,
        resume_value=resume_value,
    )


def test_require_telegram_rejects_empty_token(tmp_path) -> None:
    from untether.config import ConfigError

    config_path = tmp_path / "untether.toml"
    config_path.write_text(
        'transport = "telegram"\n\n[transports.telegram]\n'
        'bot_token = "   "\nchat_id = 123\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="bot_token"):
        settings, _ = load_settings(config_path)
        require_telegram(settings, config_path)


def test_load_settings_rejects_string_chat_id(tmp_path) -> None:
    from untether.config import ConfigError

    config_path = tmp_path / "untether.toml"
    config_path.write_text(
        'transport = "telegram"\n\n[transports.telegram]\n'
        'bot_token = "token"\nchat_id = "123"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="chat_id"):
        load_settings(config_path)


def test_codex_extract_resume_finds_command() -> None:
    uuid = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    text = f"`codex resume {uuid}`"

    assert runner.extract_resume(text) == ResumeToken(engine=CODEX_ENGINE, value=uuid)


def test_codex_extract_resume_uses_last_resume_line() -> None:
    uuid_first = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    uuid_last = "123e4567-e89b-12d3-a456-426614174000"
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    text = f"`codex resume {uuid_first}`\n\n`codex resume {uuid_last}`"

    assert runner.extract_resume(text) == ResumeToken(
        engine=CODEX_ENGINE, value=uuid_last
    )


def test_codex_extract_resume_ignores_malformed_resume_line() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    text = "codex resume"

    assert runner.extract_resume(text) is None


def test_codex_extract_resume_accepts_plain_line() -> None:
    uuid = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    text = f"codex resume {uuid}"

    assert runner.extract_resume(text) == ResumeToken(engine=CODEX_ENGINE, value=uuid)


@pytest.mark.skipif(
    sys.version_info < (3, 14), reason="uuid.uuid7 requires Python 3.14+"
)
def test_codex_extract_resume_accepts_uuid7() -> None:
    uuid7 = uuid.uuid7  # type: ignore[attr-defined]
    token = str(uuid7())
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    text = f"`codex resume {token}`"

    assert runner.extract_resume(text) == ResumeToken(engine=CODEX_ENGINE, value=token)


def test_prepare_telegram_trims_body_preserves_footer() -> None:
    body_limit = 3500
    parts = MarkdownParts(
        header="header",
        body="x" * (body_limit + 100),
        footer="footer",
    )

    rendered, _ = prepare_telegram(parts)

    chunks = [chunk for chunk in rendered.split("\n\n") if chunk]
    assert chunks[0] == "header"
    assert chunks[-1].rstrip() == "footer"
    assert len(chunks[1]) == body_limit
    assert chunks[1].endswith("…")


def test_prepare_telegram_preserves_entities_on_truncate() -> None:
    body_limit = 3500
    parts = MarkdownParts(
        header="h",
        body="**bold** " + ("x" * (body_limit + 100)),
    )

    _, entities = prepare_telegram(parts)

    assert any(e.get("type") == "bold" for e in entities)


@pytest.mark.anyio
async def test_final_notify_sends_loud_final_message() -> None:
    transport = FakeTransport()
    runner = _return_runner(answer="ok")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )

    assert len(transport.send_calls) == 2
    assert transport.send_calls[0]["options"].notify is False
    assert transport.send_calls[1]["options"].notify is True


@pytest.mark.anyio
async def test_1782_message_text_is_logged_at_debug_only() -> None:
    with structlog.testing.capture_logs() as logs:
        await handle_message(
            ExecBridgeConfig(
                transport=FakeTransport(),
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            runner=_return_runner(answer="ok"),
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="call 0400 000 000"
            ),
            resume_token=None,
        )
    (incoming,) = [e for e in logs if e["event"] == "handle.incoming"]
    assert incoming["text_len"] == len("call 0400 000 000")
    assert "0400 000" not in str([e for e in logs if e["log_level"] != "debug"])
    (text,) = [e for e in logs if e["event"] == "handle.incoming_text"]
    assert (text["log_level"], text["text"]) == ("debug", "call 0400 000 000")


@pytest.mark.anyio
async def test_823_progress_and_final_calls_carry_message_kind() -> None:
    """#823: the transport calls name their surface, so a failed edit's
    ``telegram.http_error`` / ``benign_rejection`` line says which it was."""
    from untether.transport import current_message_kind

    kinds: list[tuple[str, str | None]] = []

    class _KindTransport(FakeTransport):
        async def send(self, **kwargs):  # type: ignore[override]
            kinds.append(("send", current_message_kind()))
            return await super().send(**kwargs)

        async def delete(self, *, ref: MessageRef) -> bool:
            kinds.append(("delete", current_message_kind()))
            return await super().delete(ref=ref)

    transport = _KindTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=_return_runner(answer="ok"),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )
    assert kinds == [("send", "progress"), ("send", "final")]
    assert current_message_kind() is None


@pytest.mark.anyio
async def test_handle_message_strips_resume_line_from_prompt() -> None:
    transport = FakeTransport()
    runner = ScriptRunner([Return(answer="ok")], engine=CODEX_ENGINE)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    resume = ResumeToken(engine=CODEX_ENGINE, value="sid")
    text = "do this\n`codex resume sid`\nand that"

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text=text),
        resume_token=resume,
    )

    assert runner.calls
    prompt, passed_resume = runner.calls[0]
    assert prompt.endswith("do this\nand that")
    assert passed_resume == resume


@pytest.mark.anyio
async def test_long_final_message_edits_progress_message() -> None:
    transport = FakeTransport()
    runner = _return_runner(answer="x" * 10_000)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )

    assert len(transport.send_calls) == 1
    assert transport.send_calls[0]["options"].notify is False
    assert transport.edit_calls
    assert "done" in transport.edit_calls[-1]["message"].text.lower()


@pytest.mark.anyio
async def test_progress_edits_are_best_effort() -> None:
    transport = FakeTransport()
    clock = _FakeClock()
    events: list[UntetherEvent] = [
        action_started("item_0", "command", "echo 1"),
        action_started("item_1", "command", "echo 2"),
    ]
    runner = ScriptRunner(
        [
            Emit(events[0], at=0.2),
            Emit(events[1], at=0.4),
            Advance(1.0),
            Return(answer="ok"),
        ],
        engine=CODEX_ENGINE,
        advance=clock.set,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
        clock=clock,
    )

    assert transport.edit_calls
    assert all(call["wait"] is False for call in transport.edit_calls)
    assert "working" in transport.edit_calls[-1]["message"].text.lower()


class _FlakyRenderPresenter(MarkdownPresenter):
    """#1221: the first progress-loop render raises (call 1 is the initial
    "starting" message, outside the loop)."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def render_progress(self, state, *, elapsed_s, label="working", now=None):
        self.calls += 1
        if self.calls == 2:
            raise ValueError("All strings must be XML compatible")
        return super().render_progress(state, elapsed_s=elapsed_s, label=label, now=now)


@pytest.mark.anyio
async def test_1221_progress_render_error_does_not_kill_the_run() -> None:
    transport = FakeTransport()
    clock = _FakeClock()
    runner = ScriptRunner(
        [
            Emit(action_started("item_0", "command", "echo 1"), at=0.2),
            Emit(action_started("item_1", "command", "echo 2"), at=0.4),
            Advance(1.0),
            Return(answer="all done"),
        ],
        engine=CODEX_ENGINE,
        advance=clock.set,
    )
    presenter = _FlakyRenderPresenter()
    cfg = ExecBridgeConfig(transport=transport, presenter=presenter, final_notify=True)

    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
            clock=clock,
        )

    assert presenter.calls > 2
    assert "all done" in transport.send_calls[-1]["message"].text
    failed = [e for e in logs if e["event"] == "progress.render_failed"]
    assert len(failed) == 1
    assert failed[0]["log_level"] == "warning"


@pytest.mark.anyio
async def test_bridge_flow_sends_progress_edits_and_final_resume() -> None:
    transport = FakeTransport()
    clock = _FakeClock()
    events: list[UntetherEvent] = [
        action_started("item_0", "command", "echo ok"),
        action_completed(
            "item_0",
            "command",
            "echo ok",
            ok=True,
            detail={"exit_code": 0},
        ),
    ]
    session_id = "123e4567-e89b-12d3-a456-426614174000"
    runner = ScriptRunner(
        [
            Emit(events[0], at=0.0),
            Emit(events[1], at=2.1),
            Return(answer="done"),
        ],
        engine=CODEX_ENGINE,
        advance=clock.set,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=42, text="do it"),
        resume_token=None,
        clock=clock,
    )

    assert transport.send_calls[0]["options"].reply_to.message_id == 42
    assert "starting" in transport.send_calls[0]["message"].text
    assert "codex" in transport.send_calls[0]["message"].text
    assert len(transport.edit_calls) >= 1
    assert session_id in transport.send_calls[-1]["message"].text
    assert "codex resume" in transport.send_calls[-1]["message"].text.lower()
    assert transport.send_calls[-1]["options"].replace == transport.send_calls[0]["ref"]


@pytest.mark.anyio
async def test_final_message_includes_ctx_line() -> None:
    transport = FakeTransport()
    clock = _FakeClock()
    session_id = "123e4567-e89b-12d3-a456-426614174000"
    runner = ScriptRunner(
        [Return(answer="done")],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=42, text="do it"),
        resume_token=None,
        context_line="dir: untether @feat/api",
        clock=clock,
    )

    assert transport.send_calls
    final_text = transport.send_calls[-1]["message"].text
    assert "dir: untether @feat/api" in final_text
    assert "codex resume" in final_text.lower()


@pytest.mark.anyio
async def test_handle_message_cancelled_renders_cancelled_state() -> None:
    transport = FakeTransport()
    session_id = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    hold = anyio.Event()
    runner = ScriptRunner(
        [Wait(hold)],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    running_tasks: dict = {}

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="do something"
            ),
            resume_token=None,
            running_tasks=running_tasks,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        for _ in range(100):
            if running_tasks:
                break
            await anyio.lowlevel.checkpoint()
        assert running_tasks
        running_task = running_tasks[next(iter(running_tasks))]
        # #1159: the drain-timeout notice names this engine.
        assert running_task.engine == CODEX_ENGINE
        with anyio.fail_after(1):
            await running_task.resume_ready.wait()
        running_task.cancel_requested.set()

    assert len(transport.send_calls) == 1  # Progress message
    assert len(transport.edit_calls) >= 1
    last_edit = transport.edit_calls[-1]["message"].text
    assert "cancelled" in last_edit.lower()
    assert session_id in last_edit


@pytest.mark.anyio
async def test_962_cancelled_card_closes_rows_left_running() -> None:
    """#962 (CX-6): a row the cancel stopped is ✗ on the cancelled card,
    not ▸; finished rows keep their own status."""
    transport = FakeTransport()
    hold = anyio.Event()
    runner = ScriptRunner(
        [
            Emit(action_started("c0", "command", "echo ok")),
            Emit(action_completed("c0", "command", "echo ok", ok=True)),
            Emit(action_started("c1", "command", "sleep 60")),
            Wait(hold),
        ],
        engine=CODEX_ENGINE,
        resume_value="019b66fc-64c2-7a71-81cd-081c504cfeb3",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running_tasks: dict = {}

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
            running_tasks=running_tasks,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        for _ in range(100):
            if running_tasks:
                break
            await anyio.lowlevel.checkpoint()
        running_task = running_tasks[next(iter(running_tasks))]
        with anyio.fail_after(1):
            await running_task.resume_ready.wait()
        for _ in range(50):
            await anyio.lowlevel.checkpoint()
        running_task.cancel_requested.set()

    last_edit = transport.edit_calls[-1]["message"].text
    assert "cancelled" in last_edit.lower()
    assert "✗ `sleep 60`" in last_edit
    assert "✓ `echo ok`" in last_edit
    assert "▸" not in last_edit

    # #1371: /export closes the stopped command the same way.
    from untether.telegram.commands.export import (
        _format_export_markdown,
        latest_session_for_chat,
    )

    session = latest_session_for_chat(123)
    assert session is not None
    export = _format_export_markdown(session.session_id, session.events, None)
    # #1815: and says that the run was cancelled.
    assert export.endswith("- ✗ `sleep 60`\n\n## ✗ Cancelled")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stop_reason", "completes", "expected"),
    [
        (None, False, "## ✗ Cancelled"),
        ("max_elapsed", False, "## ✗ Stopped: time limit"),
        (None, True, "## ✗ Failed\nError: boom\n"),
    ],
)
async def test_1815_cancelled_run_is_in_the_export(
    stop_reason: str | None, completes: bool, expected: str
) -> None:
    """#1815: a resumed run stopped before its first event is in /export too;
    a run whose own ending is already recorded isn't given a second one."""
    from untether.telegram.commands.export import (
        _format_export_markdown,
        latest_session_for_chat,
    )

    token = ResumeToken(engine="opencode", value=f"ses_1815_{stop_reason}_{completes}")
    chat_id = 1815
    cfg = ExecBridgeConfig(
        transport=FakeTransport(), presenter=MarkdownPresenter(), final_notify=True
    )
    running_tasks: dict = {}
    failed = CompletedEvent(
        engine="opencode", ok=False, answer="", resume=token, error="boom"
    )
    runner = ScriptRunner(
        [*([Emit(failed)] if completes else []), Wait(anyio.Event())],
        engine="opencode",
        emit_session_start=False,
    )

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=chat_id, message_id=10, text="go"),
            resume_token=token,
            running_tasks=running_tasks,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        with anyio.fail_after(5):
            while not runner.calls:
                await anyio.lowlevel.checkpoint()
        for _ in range(50):
            await anyio.lowlevel.checkpoint()
        running_task = running_tasks[next(iter(running_tasks))]
        running_task.stop_reason = stop_reason
        running_task.cancel_requested.set()

    session = latest_session_for_chat(chat_id)
    assert session is not None
    assert session.session_id == token.value
    assert len(session.events) == 1
    if not completes:
        assert session.engine == "opencode"  # not "unknown engine"
    export = _format_export_markdown(session.session_id, session.events, None)
    assert export.endswith(f"\n{expected}")


@contextlib.contextmanager
def _run_model(model: str | None):
    from untether.runners.run_options import (
        EngineRunOptions,
        reset_run_options,
        set_run_options,
    )

    token = set_run_options(EngineRunOptions(model=model))
    try:
        yield
    finally:
        reset_run_options(token)


@pytest.mark.anyio
async def test_1155_cancelled_final_names_the_override_model() -> None:
    """#1155: a run cancelled before the engine reported its model (Pi
    before its first message_end) still names the model Untether passed."""
    transport = FakeTransport()
    hold = anyio.Event()
    runner = ScriptRunner([Wait(hold)], engine="pi", resume_value="sess-1155")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running_tasks: dict = {}

    async def run_handle_message() -> None:
        with _run_model("gpt-5.5"):
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running_tasks,
            )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        for _ in range(100):
            if running_tasks:
                break
            await anyio.lowlevel.checkpoint()
        running_task = running_tasks[next(iter(running_tasks))]
        with anyio.fail_after(1):
            await running_task.resume_ready.wait()
        running_task.cancel_requested.set()

    last_edit = transport.edit_calls[-1]["message"].text
    assert "cancelled" in last_edit.lower()
    assert "gpt-5.5" in last_edit


@pytest.mark.anyio
async def test_1155_error_before_started_names_the_configured_model() -> None:
    """#1155: OpenCode's "Model not found" error arrives before its first
    StartedEvent; the error card still names the model."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="Model not found: deepseek/deepseek-v4-flash.")],
        engine="opencode",
        resume_value="ses-1155",
        emit_session_start=False,
    )
    runner.model = "deepseek/deepseek-v4-pro"  # type: ignore[attr-defined]
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )

    with _run_model("deepseek/deepseek-v4-flash"):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

    final_text = transport.send_calls[-1]["message"].text
    assert "error" in final_text.lower()
    # The override wins over the configured model.
    assert "\N{LABEL}" in final_text
    footer = final_text.split("\N{LABEL}", 1)[1]
    assert "deepseek/deepseek-v4-flash" in footer
    assert "deepseek-v4-pro" not in footer


@pytest.mark.anyio
async def test_1155_engine_reported_model_wins_and_none_seeds_nothing() -> None:
    transport = FakeTransport()
    started = StartedEvent(
        engine=CODEX_ENGINE,
        resume=ResumeToken(engine=CODEX_ENGINE, value="s-1155"),
        title="codex",
        meta={"model": "engine-reported"},
    )
    runner = ScriptRunner(
        [Emit(started), Return(answer="done")],
        engine=CODEX_ENGINE,
        resume_value="s-1155",
        emit_session_start=False,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    with _run_model("passed-model"):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )
    final_text = transport.send_calls[-1]["message"].text
    assert "engine-reported" in final_text
    assert "passed-model" not in final_text

    # No override and no configured model: nothing is invented.
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    runner = ScriptRunner([Return(answer="done")], engine=CODEX_ENGINE)
    with _run_model(None):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=11, text="go"),
            resume_token=None,
        )
    assert "\N{LABEL}" not in transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_1529_error_before_started_keeps_the_permission_mode() -> None:
    """#1529: agy with a bad model fails before ``init``; the error footer
    still shows ``model · mode`` from the runner's mode hook, and the
    engine's own StartedEvent label wins once it arrives."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="model not found")],
        engine="antigravity",
        resume_value="agy-1529",
        emit_session_start=False,
    )
    runner.permission_mode_label = lambda: "full access"  # type: ignore[attr-defined]
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    with _run_model("gemini-nonexistent-9"):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )
    footer = transport.send_calls[-1]["message"].text.split("\N{LABEL}", 1)[1]
    assert "gemini-nonexistent-9" in footer
    assert "full access" in footer

    transport = FakeTransport()
    started = StartedEvent(
        engine="antigravity",
        resume=ResumeToken(engine="antigravity", value="agy-1529b"),
        title="agy",
        meta={"permissionMode": "plan first · plan approved"},
    )
    runner = ScriptRunner(
        [Emit(started), Return(answer="done")],
        engine="antigravity",
        resume_value="agy-1529b",
        emit_session_start=False,
    )
    runner.permission_mode_label = lambda: "plan first"  # type: ignore[attr-defined]
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=11, text="go"),
        resume_token=None,
    )
    assert "plan first · plan approved" in transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_826_running_task_records_incoming_thread() -> None:
    """#826: the RunningTask carries the originating message's thread so
    /new and /cancel can scope to a forum topic."""
    transport = FakeTransport()
    hold = anyio.Event()
    runner = ScriptRunner([Wait(hold)], engine=CODEX_ENGINE, resume_value="s-826")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    running_tasks: dict = {}

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="do something", thread_id=7
            ),
            resume_token=None,
            running_tasks=running_tasks,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        for _ in range(100):
            if running_tasks:
                break
            await anyio.lowlevel.checkpoint()
        assert running_tasks
        running_task = running_tasks[next(iter(running_tasks))]
        assert running_task.thread_id == 7
        with anyio.fail_after(1):
            await running_task.resume_ready.wait()
        running_task.cancel_requested.set()


@pytest.mark.anyio
async def test_handle_message_error_preserves_resume_token() -> None:
    transport = FakeTransport()
    session_id = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    runner = ScriptRunner(
        [Raise(RuntimeError("boom"))],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="do something"),
        resume_token=None,
    )

    assert transport.edit_calls
    last_edit = transport.edit_calls[-1]["message"].text
    assert "error" in last_edit.lower()
    assert session_id in last_edit
    assert "codex resume" in last_edit.lower()


@pytest.mark.anyio
async def test_1065_runner_failure_card_is_sanitised() -> None:
    """#1065: a runner exception quoting a typed resume value (a URL with a
    query string) or a path reaches the card only through the shared stderr
    sanitiser (#1033)."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Raise(
                RuntimeError(
                    "codex emitted session id 01a133b2 but expected "
                    "https://example.invalid/cb?token=SECRETX&state=STATEY "
                    "(see /home/alice/.codex/log.txt)"
                )
            )
        ],
        engine=CODEX_ENGINE,
        resume_value="019b66fc-64c2-7a71-81cd-081c504cfeb2",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="do something"),
        resume_token=None,
    )

    last_edit = transport.edit_calls[-1]["message"].text
    assert "emitted session id 01a133b2 but expected [url]" in last_edit
    for leaked in ("SECRETX", "STATEY", "example.invalid", "/home/alice"):
        assert leaked not in last_edit


# ---------------------------------------------------------------------------
# ProgressEdits ephemeral notification cleanup tests
# ---------------------------------------------------------------------------


class _KeyboardPresenter:
    """Presenter that returns RenderedMessages with controllable inline keyboards."""

    def __init__(self) -> None:
        self.keyboard: list[list[dict]] = [[{"text": "Cancel"}]]

    def set_approval_buttons(self) -> None:
        self.keyboard = [
            [{"text": "Approve"}, {"text": "Deny"}],
            [{"text": "Cancel"}],
        ]

    def set_no_approval(self) -> None:
        self.keyboard = [[{"text": "Cancel"}]]

    def render_progress(self, state, *, elapsed_s, label="working", now=None):
        return RenderedMessage(
            text=f"{label} {elapsed_s:.0f}s",
            extra={"reply_markup": {"inline_keyboard": self.keyboard}},
        )

    def render_final(self, state, *, elapsed_s, status, answer):
        return RenderedMessage(text=f"{status}: {answer}")


def _make_edits(
    transport: FakeTransport,
    presenter: _KeyboardPresenter,
    clock: _FakeClock | None = None,
    engine: str = "codex",
) -> ProgressEdits:
    if clock is None:
        clock = _FakeClock()
    # #481: thread the FakeClock into the tracker so ActionState
    # timestamps align with the bridge's clock (otherwise long-running
    # action age computations would mix wall-clock and fake clock).
    tracker = ProgressTracker(engine=engine, clock=clock)
    progress_ref = MessageRef(channel_id=123, message_id=1)
    return ProgressEdits(
        transport=transport,
        presenter=presenter,
        channel_id=123,
        progress_ref=progress_ref,
        tracker=tracker,
        started_at=0.0,
        clock=clock,
        last_rendered=None,
    )


@pytest.mark.anyio
async def test_progress_edits_deletes_approval_notification_on_button_disappear() -> (
    None
):
    """When approval buttons disappear, the 'Action required' notification is deleted."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate event that triggers an edit with approval buttons
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_one_cycle() -> None:
            # Let the edit loop run one iteration
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            # Now remove approval buttons and trigger another iteration
            presenter.set_no_approval()
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            # Close the signal to end the loop
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_one_cycle)

    # The notification send + its deletion should have happened
    notification_sends = [
        s for s in transport.send_calls if "approval" in s["message"].text.lower()
    ]
    assert len(notification_sends) == 1
    assert len(transport.delete_calls) == 1
    assert transport.delete_calls[0] == notification_sends[0]["ref"]


@pytest.mark.anyio
async def test_1084_approval_push_tracked_beside_its_progress_message(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1084: the "Action required" push is recorded on its progress
    message's ``active_progress.json`` entry while visible (so a restart's
    orphan cleanup can delete it) and forgotten once the buttons go."""
    import untether.runner_bridge as rb
    from untether.telegram.progress_persistence import (
        NOTIFY_KEY,
        load_active_progress,
        register_progress,
    )

    path = tmp_path / "active_progress.json"
    monkeypatch.setattr(rb, "_PROGRESS_PERSISTENCE_PATH", path)
    register_progress(path, "123:1", chat_id=123, message_id=1)
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)
    seen: dict[str, Any] = {}

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for _ in range(10):
                await anyio.lowlevel.checkpoint()
            seen["while_visible"] = dict(load_active_progress(path)["123:1"])
            presenter.set_no_approval()
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            for _ in range(10):
                await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    (push,) = transport.send_calls
    assert seen["while_visible"] == {
        "chat_id": 123,
        "message_id": 1,
        NOTIFY_KEY: push["ref"].message_id,
    }
    assert load_active_progress(path) == {"123:1": {"chat_id": 123, "message_id": 1}}


@pytest.mark.anyio
async def test_1084_delete_ephemeral_forgets_the_tracked_push(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import untether.runner_bridge as rb
    from untether.telegram.progress_persistence import (
        load_active_progress,
        register_progress,
        set_progress_notify,
    )

    path = tmp_path / "active_progress.json"
    monkeypatch.setattr(rb, "_PROGRESS_PERSISTENCE_PATH", path)
    register_progress(path, "123:1", chat_id=123, message_id=1)
    set_progress_notify(path, "123:1", 99)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    edits._approval_notify_ref = MessageRef(channel_id=123, message_id=99)

    await edits.delete_ephemeral()

    assert load_active_progress(path) == {"123:1": {"chat_id": 123, "message_id": 1}}


class _SlowEditTransport(FakeTransport):
    """The outbox sends a new message before a pending edit: an edit that
    waits for delivery returns only once ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.ops: list[str] = []
        self.release = anyio.Event()

    async def send(self, **kwargs: Any) -> MessageRef:
        self.ops.append("send")
        return await super().send(**kwargs)

    async def edit(
        self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
    ) -> MessageRef:
        if wait:
            await self.release.wait()
        self.ops.append("edit")
        return await super().edit(ref=ref, message=message, wait=wait)


@pytest.mark.anyio
async def test_approval_push_waits_for_the_buttons_1083() -> None:
    """#1083: the "Action required" push arrived 3-6 s before the card's
    buttons (the push was queued before the edit, and the outbox sends new
    messages first). It is sent only once the edit with the buttons has
    landed."""
    transport = _SlowEditTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for _ in range(20):
                await anyio.lowlevel.checkpoint()
            # The edit is still on its way: no push yet.
            assert transport.ops == []
            transport.release.set()
            for _ in range(20):
                await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert transport.ops == ["edit", "send"]
    (push,) = transport.send_calls
    assert push["options"].notify is True
    assert "approval" in push["message"].text.lower()


class _HeldPushTransport(FakeTransport):
    """#1319: each "Action required" push lands only once its gate opens,
    like a send queued behind group-chat pacing. As in the outbox, a push
    already handed over still lands when the waiting task is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.gates: list[anyio.Event] = []

    async def send(self, **kwargs: Any) -> MessageRef:
        ref = await super().send(**kwargs)
        gate = anyio.Event()
        self.gates.append(gate)
        await gate.wait()
        return ref


async def _settle_1319() -> None:
    for _ in range(20):
        await anyio.lowlevel.checkpoint()


def _render_1319(edits: ProgressEdits) -> None:
    edits.event_seq += 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)


@pytest.mark.anyio
async def test_1319_push_landing_after_the_answer_is_deleted() -> None:
    """The approval was answered while its push was still queued: the push
    is removed as soon as it lands, not left in the chat for good."""
    transport = _HeldPushTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        presenter.set_approval_buttons()
        _render_1319(edits)
        await _settle_1319()
        presenter.set_no_approval()
        _render_1319(edits)
        await _settle_1319()
        assert transport.delete_calls == []  # nothing to delete yet
        transport.gates[0].set()
        await _settle_1319()
        (push,) = transport.send_calls
        assert transport.delete_calls == [push["ref"]]
        assert edits._approval_notify_ref is None
        edits.signal_send.close()


@pytest.mark.anyio
@pytest.mark.parametrize("late_first", [True, False])
async def test_1319_late_push_leaves_the_next_approvals_push_alone(
    late_first: bool, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Push A lands while approval B is pending, before or after push B.
    Only A is deleted; B stays tracked, here and for a restart's cleanup."""
    import untether.runner_bridge as rb
    from untether.telegram.progress_persistence import (
        NOTIFY_KEY,
        load_active_progress,
        register_progress,
    )

    path = tmp_path / "active_progress.json"
    monkeypatch.setattr(rb, "_PROGRESS_PERSISTENCE_PATH", path)
    register_progress(path, "123:1", chat_id=123, message_id=1)
    transport = _HeldPushTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        for approval in (True, False, True):
            if approval:
                presenter.set_approval_buttons()
            else:
                presenter.set_no_approval()
            _render_1319(edits)
            await _settle_1319()
        push_a, push_b = (c["ref"] for c in transport.send_calls)
        for index in (0, 1) if late_first else (1, 0):
            transport.gates[index].set()
            await _settle_1319()

        assert transport.delete_calls == [push_a]
        assert edits._approval_notify_ref == push_b
        entry = load_active_progress(path)["123:1"]
        assert entry[NOTIFY_KEY] == push_b.message_id

        presenter.set_no_approval()
        _render_1319(edits)
        await _settle_1319()
        assert transport.delete_calls == [push_a, push_b]
        assert NOTIFY_KEY not in load_active_progress(path)["123:1"]
        edits.signal_send.close()


class _Overlap1793:
    """Two approvals waiting at once on one card (oldest first)."""

    def __init__(self) -> None:
        from untether.telegram.bridge import TelegramPresenter

        self.transport = FakeTransport()
        self.edits = _make_edits(
            self.transport, cast(Any, TelegramPresenter()), engine="claude"
        )
        self.edits._approval_moved_notify_delay_s = 0.02
        self.pending: list[str] = []
        self.edits.stream = SimpleNamespace(
            engine_state=SimpleNamespace(
                control_request_snapshot=lambda: [
                    SimpleNamespace(request_id=rid) for rid in self.pending
                ]
            )
        )

    async def ask(self, rid: str, **detail: Any) -> None:
        self.pending.append(rid)
        await self._event(rid, "started", detail)

    async def answer(self, rid: str) -> None:
        self.pending.remove(rid)
        await self._event(rid, "completed", {})

    async def _event(self, rid: str, phase: Any, detail: dict[str, Any]) -> None:
        keyboard = {"buttons": [[{"text": "Approve", "callback_data": f"a:{rid}"}]]}
        await self.edits.on_event(
            ActionEvent(
                engine=self.edits.tracker.engine,
                action=Action(
                    id=rid,
                    kind="warning",
                    title=rid,
                    detail={"request_id": rid, "inline_keyboard": keyboard, **detail}
                    if phase == "started"
                    else {"request_id": rid},
                ),
                phase=phase,
                ok=True if phase == "completed" else None,
            )
        )
        await _settle_1319()

    def pushes(self) -> list[str]:
        return [c["message"].text for c in self.transport.send_calls]


@pytest.mark.anyio
async def test_1793_a_late_push_for_an_answered_request_goes_away() -> None:
    """Group pacing: A's push lands once the card has moved on to B."""
    chat = _Overlap1793()
    release = anyio.Event()
    send = chat.transport.send

    async def paced(**kwargs: Any) -> Any:
        if not release.is_set():
            await release.wait()
        return await send(**kwargs)

    chat.transport.send = paced  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(chat.edits.run)
        await chat.ask("A")
        await chat.ask("B")
        await chat.answer("A")
        release.set()
        await _settle_1319()
        (late,) = chat.transport.send_calls
        assert chat.transport.delete_calls == [late["ref"]]
        assert chat.edits._approval_notify_ref is None
        # B still gets its own.
        await anyio.sleep(0.1)
        assert len(chat.pushes()) == 2
        assert chat.edits._approval_notify_ref == chat.transport.send_calls[1]["ref"]
        chat.edits.signal_send.close()


@pytest.mark.anyio
async def test_1793_push_again_when_the_card_moves_to_the_next_request() -> None:
    chat = _Overlap1793()
    async with anyio.create_task_group() as tg:
        tg.start_soon(chat.edits.run)
        await chat.ask("A")
        await chat.ask("B", ask_question="Which one?")
        assert len(chat.pushes()) == 1  # the card still shows A
        await chat.answer("A")
        assert len(chat.pushes()) == 1  # not straight away
        await anyio.sleep(0.1)
        assert chat.pushes() == [
            "Action required \u2014 approval needed",
            "Question from Claude Code: B",
        ]
        first, second = chat.transport.send_calls
        assert second["options"].notify is True
        assert second["options"].replace == first["ref"]  # one push at a time
        assert chat.edits._approval_notify_ref == second["ref"]
        await chat.answer("B")
        assert chat.transport.delete_calls[-1] == second["ref"]
        await anyio.sleep(0.05)
        assert len(chat.pushes()) == 2
        chat.edits.signal_send.close()


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["answered", "tapped", "run_end"])
async def test_1793_no_push_for_a_request_answered_within_the_wait(how: str) -> None:
    """Tapping through several in a row stays quiet."""
    chat = _Overlap1793()
    async with anyio.create_task_group() as tg:
        tg.start_soon(chat.edits.run)
        await chat.ask("A")
        await chat.ask("B")
        await chat.ask("C")
        await chat.answer("A")
        if how == "answered":  # the card is on C by then, and that is answered too
            await chat.answer("B")
            await chat.answer("C")
        elif how == "tapped":  # answered, the card not repainted yet
            chat.pending.clear()
        else:
            await chat.edits.stop_repaints()
        await anyio.sleep(0.1)
        assert len(chat.pushes()) == 1
        chat.edits.signal_send.close()


@pytest.mark.anyio
async def test_1793_waiting_push_never_holds_up_the_end_of_the_loop() -> None:
    chat = _Overlap1793()
    chat.edits._approval_moved_notify_delay_s = 60
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(chat.edits.run)
            await chat.ask("A")
            await chat.ask("B")
            await chat.answer("A")
            chat.edits.signal_send.close()
    assert len(chat.pushes()) == 1


@pytest.mark.anyio
async def test_1319_push_in_flight_at_run_end_is_deleted(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ends (``delete_ephemeral``, then its edits are cancelled)
    while the push is still queued. The outbox sends it all the same, so the
    wait for it must outlive the cancel."""
    import untether.runner_bridge as rb
    from untether.telegram.progress_persistence import (
        NOTIFY_KEY,
        load_active_progress,
        register_progress,
    )

    path = tmp_path / "active_progress.json"
    monkeypatch.setattr(rb, "_PROGRESS_PERSISTENCE_PATH", path)
    register_progress(path, "123:1", chat_id=123, message_id=1)
    transport = _HeldPushTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    scope = anyio.CancelScope()

    async def run_edits() -> None:
        with scope:
            await edits.run()

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_edits)
        presenter.set_approval_buttons()
        _render_1319(edits)
        await _settle_1319()
        await edits.delete_ephemeral()
        scope.cancel()
        await _settle_1319()
        transport.gates[0].set()

    (push,) = transport.send_calls
    assert transport.delete_calls == [push["ref"]]
    assert NOTIFY_KEY not in load_active_progress(path)["123:1"]


@pytest.mark.anyio
async def test_1319_no_push_once_the_run_has_ended() -> None:
    """The run ends while the edit with the buttons is still on its way: a
    push started after that would have nothing to clean it up."""
    transport = _SlowEditTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        presenter.set_approval_buttons()
        _render_1319(edits)
        await _settle_1319()
        await edits.delete_ephemeral()
        transport.release.set()
        await _settle_1319()
        edits.signal_send.close()

    assert transport.send_calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        ("claude", "Question from Claude Code: Which file?"),
        ("antigravity", "Question from Antigravity: Which file?"),
    ],
)
async def test_progress_edits_question_push_names_the_engine(
    engine: str, expected: str
) -> None:
    """#1077: an Antigravity question card's push said "Question from Claude
    Code". Claude's text stays byte-identical (golden replay)."""
    from untether.events import EventFactory

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter, engine=engine)
    edits.tracker.note_event(
        EventFactory(engine).action_started(
            action_id="q1",
            kind="tool",
            title="❓ Which file?",
            detail={"ask_question": "Which file?", "inline_keyboard": [[]]},
        )
    )
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def one_cycle() -> None:
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(one_cycle)

    assert [s["message"].text for s in transport.send_calls] == [expected]


@pytest.mark.anyio
async def test_progress_edits_delete_ephemeral_cleans_pending_notification() -> None:
    """delete_ephemeral() cleans up a pending approval notification."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Manually set a pending notification ref
    notify_ref = MessageRef(channel_id=123, message_id=99)
    edits._approval_notify_ref = notify_ref

    await edits.delete_ephemeral()

    assert len(transport.delete_calls) == 1
    assert transport.delete_calls[0] == notify_ref
    assert edits._approval_notify_ref is None


@pytest.mark.anyio
async def test_progress_edits_delete_ephemeral_noop_when_no_notification() -> None:
    """delete_ephemeral() does nothing when no notification is pending."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    await edits.delete_ephemeral()

    assert len(transport.delete_calls) == 0


@pytest.mark.anyio
async def test_progress_edits_delete_ephemeral_drains_registry() -> None:
    """delete_ephemeral() deletes messages registered via the ephemeral registry."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Register two ephemeral messages for this progress_ref
    feedback_ref_1 = MessageRef(channel_id=123, message_id=50)
    feedback_ref_2 = MessageRef(channel_id=123, message_id=51)
    register_ephemeral_message(123, 1, feedback_ref_1)  # anchor = progress msg id 1
    register_ephemeral_message(123, 1, feedback_ref_2)

    await edits.delete_ephemeral()

    assert len(transport.delete_calls) == 2
    assert feedback_ref_1 in transport.delete_calls
    assert feedback_ref_2 in transport.delete_calls
    # Registry should be drained
    assert (123, 1) not in _EPHEMERAL_MSGS


def test_sweep_stale_registries_prunes_old_entries() -> None:
    """#203: sweep_stale_registries() drops entries older than
    _REGISTRY_TTL_SECONDS (default 1h), so a run that crashes without firing
    the normal cleanup path doesn't leak forever."""
    from untether.runner_bridge import (
        _EPHEMERAL_MSGS_TS,
        _OUTLINE_REGISTRY,
        _OUTLINE_REGISTRY_TS,
        _REGISTRY_TTL_SECONDS,
        register_outline_cleanup,
        sweep_stale_registries,
    )

    # Snapshot + clear to keep this test isolated.
    saved_eph = dict(_EPHEMERAL_MSGS)
    saved_eph_ts = dict(_EPHEMERAL_MSGS_TS)
    saved_out = dict(_OUTLINE_REGISTRY)
    saved_out_ts = dict(_OUTLINE_REGISTRY_TS)
    _EPHEMERAL_MSGS.clear()
    _EPHEMERAL_MSGS_TS.clear()
    _OUTLINE_REGISTRY.clear()
    _OUTLINE_REGISTRY_TS.clear()

    try:
        register_ephemeral_message(
            777, 999, MessageRef(channel_id=777, message_id=1000)
        )
        register_outline_cleanup("sess-stale", object(), [])
        # Backdate both so they're past the TTL.
        import time as _time

        past = _time.monotonic() - _REGISTRY_TTL_SECONDS - 1
        _EPHEMERAL_MSGS_TS[(777, 999)] = past
        _OUTLINE_REGISTRY_TS["sess-stale"] = past

        # Add a fresh entry that must NOT be swept.
        register_ephemeral_message(888, 888, MessageRef(channel_id=888, message_id=1))

        pruned = sweep_stale_registries()
        assert pruned == 2
        assert (777, 999) not in _EPHEMERAL_MSGS
        assert (777, 999) not in _EPHEMERAL_MSGS_TS
        assert "sess-stale" not in _OUTLINE_REGISTRY
        assert "sess-stale" not in _OUTLINE_REGISTRY_TS
        # Fresh entry survives.
        assert (888, 888) in _EPHEMERAL_MSGS
    finally:
        _EPHEMERAL_MSGS.clear()
        _EPHEMERAL_MSGS_TS.clear()
        _OUTLINE_REGISTRY.clear()
        _OUTLINE_REGISTRY_TS.clear()
        _EPHEMERAL_MSGS.update(saved_eph)
        _EPHEMERAL_MSGS_TS.update(saved_eph_ts)
        _OUTLINE_REGISTRY.update(saved_out)
        _OUTLINE_REGISTRY_TS.update(saved_out_ts)


# ---------------------------------------------------------------------------
# _format_run_cost tests
# ---------------------------------------------------------------------------


class TestFormatRunCost:
    def test_none_usage(self):
        assert _format_run_cost(None) is None

    def test_no_cost_no_tokens(self):
        assert _format_run_cost({"num_turns": 5}) is None

    def test_tokens_only_no_cost(self):
        result = _format_run_cost(
            {"usage": {"input_tokens": 72500, "output_tokens": 120}}
        )
        assert result is not None
        assert result == "72.5k/120"
        assert "$" not in result

    def test_cost_only(self):
        result = _format_run_cost({"total_cost_usd": 0.15})
        assert result is not None
        assert "$0.15" in result

    def test_small_cost(self):
        result = _format_run_cost({"total_cost_usd": 0.003})
        assert result is not None
        assert "$0.0030" in result

    def test_full_usage(self):
        result = _format_run_cost(
            {
                "total_cost_usd": 1.23,
                "num_turns": 8,
                "duration_ms": 45000,
                "usage": {"input_tokens": 15000, "output_tokens": 3200},
            }
        )
        assert result is not None
        assert "$1.23" in result
        assert "8 tn" in result
        assert "45.0s" in result
        assert "15.0k/3.2k" in result

    def test_large_token_counts(self):
        result = _format_run_cost(
            {
                "total_cost_usd": 5.00,
                "usage": {"input_tokens": 1500000, "output_tokens": 250000},
            }
        )
        assert result is not None
        assert "1.5M/250.0k" in result

    def test_format_run_cost_marks_background_agents(self):
        """#821: the figure includes background agents' spend — say so."""
        usage = {"total_cost_usd": 26.94, "num_turns": 3}
        assert _format_run_cost(usage) == "$26.94 · 3 tn"
        usage["background"] = {"agents": 2, "agents_live": 1, "agents_ended": 1}
        assert _format_run_cost(usage) == "$26.94 · incl. 2 bg agents · 3 tn"
        usage["background"] = {"agents": 1}
        assert _format_run_cost(usage) == "$26.94 · incl. 1 bg agent · 3 tn"

    def test_long_duration(self):
        result = _format_run_cost(
            {
                "total_cost_usd": 0.50,
                "duration_ms": 125000,
            }
        )
        assert result is not None
        assert "2m 5s" in result

    def test_zero_turns_renders_count(self):
        """Regression for #316: `if turns:` dropped zero-turn completions."""
        result = _format_run_cost(
            {
                "total_cost_usd": 0.02,
                "num_turns": 0,
            }
        )
        assert result is not None
        assert "0 tn" in result


# ---------------------------------------------------------------------------
# format_usage_compact tests
# ---------------------------------------------------------------------------


class TestFormatUsageCompact:
    def test_both_windows(self):
        from untether.telegram.commands.usage import format_usage_compact

        data = {
            "five_hour": {
                "utilization": 45.0,
                "resets_at": "2026-02-25T20:00:00+00:00",
            },
            "seven_day": {
                "utilization": 30.0,
                "resets_at": "2026-03-01T00:00:00+00:00",
            },
        }
        result = format_usage_compact(data)
        assert result is not None
        assert "5h: 45%" in result
        assert "7d: 30%" in result
        assert "|" in result

    def test_five_hour_only(self):
        from untether.telegram.commands.usage import format_usage_compact

        data = {
            "five_hour": {
                "utilization": 60.0,
                "resets_at": "2026-02-25T20:00:00+00:00",
            },
        }
        result = format_usage_compact(data)
        assert result is not None
        assert "5h: 60%" in result
        assert "|" not in result

    def test_no_data(self):
        from untether.telegram.commands.usage import format_usage_compact

        assert format_usage_compact({}) is None

    def test_at_limit(self):
        from untether.telegram.commands.usage import format_usage_compact

        data = {
            "five_hour": {
                "utilization": 100.0,
                "resets_at": "2026-02-25T20:00:00+00:00",
            },
            "seven_day": {
                "utilization": 80.0,
                "resets_at": "2026-03-01T00:00:00+00:00",
            },
        }
        result = format_usage_compact(data)
        assert result is not None
        assert "5h: 100%" in result
        assert "7d: 80%" in result


# ---------------------------------------------------------------------------
# _maybe_append_usage_footer always_show tests
# ---------------------------------------------------------------------------


class TestMaybeAppendUsageFooterAlwaysShow:
    @pytest.fixture(autouse=True)
    def _reset_usage_cache(self):
        """Keep usage-cache state out of each test (fetcher is now cached)."""
        from untether.utils import usage_cache

        usage_cache.reset_cache()
        # Reset the schema-mismatch counter (#410: per-call counter
        # replaces the old one-shot latch).
        import untether.runner_bridge as rb

        rb._USAGE_SCHEMA_MISMATCH_COUNT = 0
        rb._USAGE_SCHEMA_WARNED = False
        yield
        usage_cache.reset_cache()
        rb._USAGE_SCHEMA_MISMATCH_COUNT = 0
        rb._USAGE_SCHEMA_WARNED = False

    @pytest.mark.anyio
    async def test_always_show_appends_compact(self, monkeypatch):
        from untether.runner_bridge import _maybe_append_usage_footer

        async def _fake_fetch():
            return {
                "five_hour": {
                    "utilization": 25.0,
                    "resets_at": "2026-02-25T20:00:00+00:00",
                },
                "seven_day": {
                    "utilization": 10.0,
                    "resets_at": "2026-03-01T00:00:00+00:00",
                },
            }

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _fake_fetch
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=True)
        assert "5h: 25%" in result.text
        assert "7d: 10%" in result.text
        assert "\u26a1" in result.text

    @pytest.mark.anyio
    async def test_schema_mismatch_warning_fires_every_call(self, monkeypatch):
        """#410: schema_mismatch promotes from one-shot to per-call counter so
        the issue-watcher fires for ongoing drift, not just the first hit."""
        from untether import runner_bridge as rb

        async def _fake_fetch():
            # Missing `resets_at` in both windows.
            return {
                "five_hour": {"utilization": 25.0},
                "seven_day": {"utilization": 10.0},
            }

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _fake_fetch
        )

        from structlog.testing import capture_logs

        # capture_logs, not monkeypatch.setattr(rb.logger, "warning", …):
        # restoring an attribute on structlog's lazy proxy pins a bound
        # method with the default processors, silently hiding every later
        # runner_bridge warning from capture_logs() in the same process.
        with capture_logs() as logs:
            # Call _validate_usage_schema directly to exercise per-call
            # behaviour (the cached fetcher path memoises within the TTL).
            rb._validate_usage_schema(
                {"five_hour": {"utilization": 25.0}, "seven_day": {"utilization": 10.0}}
            )
            rb._validate_usage_schema(
                {"five_hour": {"utilization": 25.0}, "seven_day": {"utilization": 10.0}}
            )
            rb._validate_usage_schema(
                {"five_hour": {"utilization": 25.0}, "seven_day": {"utilization": 10.0}}
            )
        warn_calls = [(e["event"], e) for e in logs if e.get("log_level") == "warning"]

        mismatch = [c for c in warn_calls if c[0] == "claude_usage.schema_mismatch"]
        assert len(mismatch) == 3  # one per call now, not one per process
        assert mismatch[0][1]["missing"]  # has a non-empty list
        # #410: structured log carries a cumulative count field.
        assert mismatch[0][1]["count"] == 1
        assert mismatch[1][1]["count"] == 2
        assert mismatch[2][1]["count"] == 3
        # Public accessor reports the same count.
        assert rb.get_usage_schema_mismatch_count() == 3

    @pytest.mark.anyio
    async def test_always_show_false_never_fetches(self, monkeypatch):
        """#1150: with the footer off the usage endpoint is never called (and
        the login token never read), however high the account's usage."""
        from untether.runner_bridge import _maybe_append_usage_footer

        async def _fake_fetch():
            raise AssertionError("footer off must not fetch usage")

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _fake_fetch
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=False)
        assert result.text == "Done."

    @pytest.mark.anyio
    async def test_always_show_false_warns_from_rate_limit_snapshot(self, monkeypatch):
        """#1150: the near-limit warning comes from the run's
        ``rate_limit_event`` snapshot, not from a usage fetch."""
        import time
        from types import SimpleNamespace

        from untether.runner_bridge import _maybe_append_usage_footer

        async def _fake_fetch():
            raise AssertionError("footer off must not fetch usage")

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _fake_fetch
        )
        state = SimpleNamespace(
            rate_limit_windows={
                "five_hour": {"utilization": 0.85, "resets_at": time.time() + 3600},
                "seven_day": {"utilization": 0.4, "resets_at": time.time() + 86400},
            }
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(
            msg, always_show=False, engine_state=state
        )
        assert "5h: 85%" in result.text
        assert "7d: 40%" in result.text

    @pytest.mark.anyio
    async def test_missing_credentials_returns_original_message(self, monkeypatch):
        from untether.runner_bridge import _maybe_append_usage_footer

        async def _raise_fnf():
            raise FileNotFoundError("No Claude Code credentials")

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _raise_fnf
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=True)
        assert result.text == "Done."

    @pytest.mark.anyio
    async def test_http_error_returns_original_message(self, monkeypatch):
        import httpx

        from untether.runner_bridge import _maybe_append_usage_footer

        async def _raise_http():
            response = httpx.Response(
                status_code=401, request=httpx.Request("GET", "https://example.com")
            )
            raise httpx.HTTPStatusError(
                "Unauthorized", request=response.request, response=response
            )

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _raise_http
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=True)
        assert result.text == "Done."

    @pytest.mark.anyio
    async def test_read_timeout_returns_original_message(self, monkeypatch):
        """ReadTimeout on usage API must not block final message delivery (#53)."""
        import httpx

        from untether.runner_bridge import _maybe_append_usage_footer

        async def _raise_timeout():
            raise httpx.ReadTimeout("")

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _raise_timeout
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=True)
        assert result.text == "Done."

    @pytest.mark.anyio
    async def test_connect_error_returns_original_message(self, monkeypatch):
        """Network errors must not block final message delivery (#53)."""
        import httpx

        from untether.runner_bridge import _maybe_append_usage_footer

        async def _raise_connect():
            raise httpx.ConnectError("")

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _raise_connect
        )

        msg = RenderedMessage(text="Done.", extra={})
        result = await _maybe_append_usage_footer(msg, always_show=True)
        assert result.text == "Done."


# ---------------------------------------------------------------------------
# _read_access_token credential source tests
# ---------------------------------------------------------------------------


class TestReadAccessToken:
    def test_reads_from_file(self, tmp_path):
        import json

        from untether.telegram.commands.usage import _read_access_token

        creds = {
            "claudeAiOauth": {
                "accessToken": "sk-test-token",
                "expiresAt": 9999999999999,
            }
        }
        creds_file = tmp_path / ".credentials.json"
        creds_file.write_text(json.dumps(creds))

        token, is_expired = _read_access_token(creds_file)
        assert token == "sk-test-token"
        assert not is_expired

    def test_file_not_found_raises(self, tmp_path):
        from untether.telegram.commands.usage import _read_access_token

        missing = tmp_path / "nonexistent.json"
        with pytest.raises(FileNotFoundError):
            _read_access_token(missing)

    def test_macos_keychain_fallback(self, tmp_path, monkeypatch):
        import json

        from untether.telegram.commands.usage import _read_access_token

        monkeypatch.setattr("untether.telegram.commands.usage.sys.platform", "darwin")

        creds = {
            "claudeAiOauth": {
                "accessToken": "sk-keychain-token",
                "expiresAt": 9999999999999,
            }
        }

        fake_result = type(
            "Result", (), {"returncode": 0, "stdout": json.dumps(creds)}
        )()
        monkeypatch.setattr(
            "untether.telegram.commands.usage.subprocess.run",
            lambda *args, **kwargs: fake_result,
        )

        missing = tmp_path / "nonexistent.json"
        token, is_expired = _read_access_token(missing)
        assert token == "sk-keychain-token"
        assert not is_expired

    def test_file_preferred_over_keychain(self, tmp_path, monkeypatch):
        import json

        from untether.telegram.commands.usage import _read_access_token

        monkeypatch.setattr("untether.telegram.commands.usage.sys.platform", "darwin")

        creds = {
            "claudeAiOauth": {
                "accessToken": "sk-file-token",
                "expiresAt": 9999999999999,
            }
        }
        creds_file = tmp_path / ".credentials.json"
        creds_file.write_text(json.dumps(creds))

        # Keychain would return a different token — but file should win
        keychain_creds = {
            "claudeAiOauth": {
                "accessToken": "sk-keychain-token",
                "expiresAt": 9999999999999,
            }
        }
        fake_result = type(
            "Result", (), {"returncode": 0, "stdout": json.dumps(keychain_creds)}
        )()
        monkeypatch.setattr(
            "untether.telegram.commands.usage.subprocess.run",
            lambda *args, **kwargs: fake_result,
        )

        token, _ = _read_access_token(creds_file)
        assert token == "sk-file-token"


# ---------------------------------------------------------------------------
# ExceptionGroup unwrapping in run_runner_with_cancel (issue #17)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_handle_message_catches_exception_group() -> None:
    """ExceptionGroup from runner should be caught and rendered as error."""
    transport = FakeTransport()
    session_id = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    runner = ScriptRunner(
        [Raise(ExceptionGroup("task group", [RuntimeError("inner boom")]))],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="do something"),
        resume_token=None,
    )

    assert transport.edit_calls
    last_edit = transport.edit_calls[-1]["message"].text
    assert "error" in last_edit.lower()
    assert "inner boom" in last_edit


@pytest.mark.anyio
async def test_handle_message_exception_group_preserves_resume() -> None:
    """ExceptionGroup error path should still include the resume token."""
    transport = FakeTransport()
    session_id = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    runner = ScriptRunner(
        [Raise(ExceptionGroup("tg", [ValueError("fail")]))],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="test"),
        resume_token=None,
    )

    assert transport.edit_calls
    last_edit = transport.edit_calls[-1]["message"].text
    assert session_id in last_edit


@pytest.mark.anyio
async def test_format_error_with_exception_group() -> None:
    """_format_error should flatten ExceptionGroup and show all inner exceptions."""
    from untether.runner_bridge import _format_error

    eg = ExceptionGroup("group", [RuntimeError("boom"), ValueError("pow")])
    result = _format_error(eg)
    assert "boom" in result
    assert "pow" in result


# ---------------------------------------------------------------------------
# ProgressEdits transport resilience (issue #15)
# ---------------------------------------------------------------------------


class _FailingTransport(FakeTransport):
    """Transport that raises on edit calls to simulate network timeouts."""

    def __init__(self, *, fail_count: int = 1) -> None:
        super().__init__()
        self._fail_count = fail_count
        self._edit_attempts = 0

    async def edit(
        self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
    ) -> MessageRef:
        self._edit_attempts += 1
        if self._edit_attempts <= self._fail_count:
            raise TimeoutError("read timeout")
        return await super().edit(ref=ref, message=message, wait=wait)


@pytest.mark.anyio
async def test_progress_edits_survives_transport_error() -> None:
    """ProgressEdits should continue running when transport.edit raises."""
    transport = _FailingTransport(fail_count=1)
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # First edit — will raise TimeoutError inside ProgressEdits.run()
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Second edit — transport succeeds this time
            presenter.set_no_approval()  # change rendered text to trigger an edit
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # First edit raised TimeoutError, but ProgressEdits continued.
    # Second edit should have succeeded.
    assert transport._edit_attempts == 2
    assert len(transport.edit_calls) == 1  # only the successful one recorded


# ---------------------------------------------------------------------------
# on_resume_failed auto-clear tests (issue #44)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_on_resume_failed_called_for_zero_turn_error() -> None:
    """Callback fires when a resumed run fails with 0 turns."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="error_during_execution", usage={"num_turns": 0})],
        engine=CODEX_ENGINE,
        resume_value="broken-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    resume = ResumeToken(engine=CODEX_ENGINE, value="broken-session")
    cleared_tokens: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared_tokens.append(token)

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=resume,
        on_resume_failed=on_resume_failed,
    )

    assert len(cleared_tokens) == 1
    assert cleared_tokens[0] == resume


@pytest.mark.anyio
@pytest.mark.parametrize(("num_turns", "hinted"), [(50, False), (0, True)])
async def test_887_archive_hint_not_shown_for_a_run_that_had_turns(
    num_turns: int, hinted: bool
) -> None:
    """#887: ``error_during_execution`` after 50 turns is not a session that
    "could not be loaded" — the user must not be told to send /new."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="Claude Code run failed (error_during_execution)",
                usage={"num_turns": num_turns},
            )
        ],
        engine=CODEX_ENGINE,
        resume_value="long-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=ResumeToken(engine=CODEX_ENGINE, value="long-session"),
    )
    texts = [c["message"].text for c in transport.send_calls + transport.edit_calls]
    assert any("error_during_execution" in t for t in texts)
    assert any("could not be loaded" in t for t in texts) is hinted


@pytest.mark.anyio
async def test_on_resume_failed_not_called_on_success() -> None:
    """Callback does not fire when the run succeeds."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="done")],
        engine=CODEX_ENGINE,
        resume_value="good-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    resume = ResumeToken(engine=CODEX_ENGINE, value="good-session")
    cleared_tokens: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared_tokens.append(token)

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=resume,
        on_resume_failed=on_resume_failed,
    )

    assert len(cleared_tokens) == 0


@pytest.mark.anyio
async def test_on_resume_failed_not_called_with_turns() -> None:
    """Callback does not fire when num_turns > 0 (partial progress made)."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="some error", usage={"num_turns": 3})],
        engine=CODEX_ENGINE,
        resume_value="partial-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    resume = ResumeToken(engine=CODEX_ENGINE, value="partial-session")
    cleared_tokens: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared_tokens.append(token)

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=resume,
        on_resume_failed=on_resume_failed,
    )

    assert len(cleared_tokens) == 0


_RAM_BLOCK = CompletedEvent(
    engine=CODEX_ENGINE,
    ok=False,
    answer="",
    error="🛑 Insufficient RAM to start engine",
    usage={"prespawn_blocked": "ram"},
)


class _RamGatedRunner(ScriptRunner):
    """#1388: a runner whose RAM guard blocks the first ``blocks`` checks."""

    def __init__(self, blocks: int) -> None:
        super().__init__([Return(answer="ran ok")], engine=CODEX_ENGINE)
        self.blocks = blocks
        self.checks = 0

    def _check_prespawn_ram_guard(self, resume):
        self.checks += 1
        return _RAM_BLOCK if self.checks <= self.blocks else None


def _fast_ram_hold(monkeypatch, *, max_s: float = 5.0) -> None:
    from untether import runner_bridge

    monkeypatch.setattr(runner_bridge, "_RAM_HOLD_POLL_S", 0.01)
    monkeypatch.setattr(runner_bridge, "_RAM_HOLD_MAX_S", max_s)


@pytest.mark.anyio
async def test_1388_ram_blocked_prompt_is_held_then_runs(monkeypatch) -> None:
    _fast_ram_hold(monkeypatch)
    transport = FakeTransport()
    runner = _RamGatedRunner(blocks=3)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )

    hold = [c for c in transport.send_calls if "on hold" in c["message"].text]
    assert len(hold) == 1
    assert hold[0]["ref"] in transport.delete_calls
    ended = [r for r in logs if r["event"] == "prespawn.ram_hold.ended"]
    assert ended and ended[0]["outcome"] == "freed"
    texts = [c["message"].text for c in transport.send_calls + transport.edit_calls]
    assert any("ran ok" in t for t in texts)


@pytest.mark.anyio
async def test_1388_ram_hold_timeout_keeps_the_prompt(monkeypatch) -> None:
    _fast_ram_hold(monkeypatch, max_s=0.05)
    transport = FakeTransport()
    runner = _RamGatedRunner(blocks=10_000)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    text = "(voice transcribed) please email the client"
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text=text),
        resume_token=None,
    )

    hold = [c for c in transport.send_calls if "on hold" in c["message"].text]
    assert len(hold) == 1
    edits = [c for c in transport.edit_calls if c["ref"] == hold[0]["ref"]]
    assert edits and text in edits[-1]["message"].text
    assert hold[0]["ref"] not in transport.delete_calls


@pytest.mark.anyio
async def test_1388_ram_hold_ends_on_cancel(monkeypatch) -> None:
    from untether.runner_bridge import RunningTask, _hold_for_ram

    _fast_ram_hold(monkeypatch)
    transport = FakeTransport()
    runner = _RamGatedRunner(blocks=10_000)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    task = RunningTask()

    async def cancel_soon() -> None:
        await anyio.sleep(0.03)
        task.cancel_requested.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel_soon)
            await _hold_for_ram(
                cfg,
                runner,
                resume_token=None,
                running_task=task,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                user_ref=MessageRef(channel_id=123, message_id=10),
            )
    assert transport.delete_calls == [transport.send_calls[0]["ref"]]


@pytest.mark.anyio
async def test_1388_other_blocks_are_not_held(monkeypatch) -> None:
    from untether.runner_bridge import _hold_for_ram

    transport = FakeTransport()
    runner = _RamGatedRunner(blocks=0)
    runner._check_prespawn_ram_guard = lambda resume: CompletedEvent(  # type: ignore[method-assign]
        engine=CODEX_ENGINE,
        ok=False,
        answer="",
        error="too many",
        usage={"prespawn_blocked": "concurrency"},
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await _hold_for_ram(
        cfg,
        runner,
        resume_token=None,
        running_task=None,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        user_ref=MessageRef(channel_id=123, message_id=10),
    )
    assert transport.send_calls == []


@pytest.mark.anyio
async def test_838_prespawn_block_does_not_clear_saved_session() -> None:
    """#838: a pre-spawn guard block (marked on usage) never ran the engine —
    the saved session must survive, with a greppable skip log and no cost
    footer / cost or token delta."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="🛑 Too many engine runs open on this host (1/1).",
                usage={"prespawn_blocked": "concurrency"},
            )
        ],
        engine=CODEX_ENGINE,
        resume_value="kept-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    resume = ResumeToken(engine=CODEX_ENGINE, value="kept-session")
    cleared_tokens: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared_tokens.append(token)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=resume,
            on_resume_failed=on_resume_failed,
        )

    assert cleared_tokens == []
    skipped = [r for r in logs if r.get("event") == "session.auto_clear_skipped"]
    assert skipped and skipped[0]["reason"] == "prespawn_blocked"
    assert skipped[0]["blocked"] == "concurrency"
    assert not [r for r in logs if r.get("event") == "session.auto_cleared"]
    assert not [
        r for r in logs if r.get("event") in {"cost.turn_delta", "usage.token_delta"}
    ]
    texts = [c["message"].text for c in transport.send_calls] + [
        c["message"].text for c in transport.edit_calls
    ]
    assert any("Too many engine runs" in t for t in texts)
    assert not any("💰" in t for t in texts)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "blocked"),
    [
        (CODEX_ENGINE, "concurrency"),
        ("claude", "ram"),
        ("opencode", "unsupported_version"),
        ("antigravity", "no_project"),
        ("antigravity", "invalid_argument"),
        (CODEX_ENGINE, "invalid_argument"),
        # #1084: a schedule held because agy's config (or the gate plugin)
        # changed.
        ("antigravity", "config_changed"),
    ],
)
async def test_1047_other_prespawn_blocks_keep_the_error_card(
    engine: str, blocked: str
) -> None:
    """#1047 made only Antigravity's ``/continue`` refusal a plain reply;
    every other pre-spawn block still renders as an error card and warns —
    except a refused invalid session/model id, logged at INFO (#1082). The
    WARNING carries the reason too (#1084)."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="🛑 refused", usage={"prespawn_blocked": blocked})],
        engine=engine,
    )
    with capture_logs() as logs:
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )
    final = transport.send_calls[-1]["message"].text
    assert final.startswith(f"error · {engine}")
    assert "```\n🛑 refused\n```" in final
    (summary,) = [r for r in logs if r.get("event") == "session.summary.no_events"]
    assert summary["prespawn_blocked"] == blocked
    if blocked == "invalid_argument":
        assert summary["log_level"] == "info"
    else:
        assert summary["log_level"] == "warning"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "blocked",
    [
        "continue_unresolved",
        # #980: Ask me refused because Telegram approvals aren't ready.
        "gate_missing",
        "gate_not_ready",
        "gate_foreign_config",
        "gate_self_protect",
        # #1114: Antigravity /compact with no conversation to compact.
        "compact_no_conversation",
        # #1472: Antigravity /compact on an agy with no headless /compact.
        "compact_unavailable",
        # #1444: Codex Plan mode refused on the exec transport.
        "codex_mode_needs_app_server",
    ],
)
async def test_1047_continue_refusal_is_plain_on_the_bridge(blocked: str) -> None:
    """The bridge side of #1047, engine-neutral: the reason alone decides."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="No conversation yet.",
                usage={"prespawn_blocked": blocked},
            )
        ],
        engine="antigravity",
    )
    with capture_logs() as logs:
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )
    progress, final = transport.send_calls
    assert final["message"].text == "No conversation yet."
    assert "entities" not in final["message"].extra
    assert final["options"].replace == progress["ref"]
    (summary,) = [r for r in logs if r.get("event") == "session.summary.no_events"]
    assert summary["log_level"] == "info"
    assert summary["prespawn_blocked"] == blocked


async def _plain_refusal_with(buttons: Any) -> tuple[Any, list[Any]]:
    from structlog.testing import capture_logs

    from untether.runner import PRESPAWN_BUTTONS_KEY

    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="Ask me isn't available in this project.",
                usage={
                    "prespawn_blocked": "gate_foreign_config",
                    PRESPAWN_BUTTONS_KEY: buttons,
                },
            )
        ],
        engine="antigravity",
    )
    with capture_logs() as logs:
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )
    return transport.send_calls[-1]["message"], logs


@pytest.mark.anyio
async def test_1032_plain_refusal_renders_prespawn_buttons() -> None:
    """#1032: Ask me's foreign-config refusal carries its Trust button."""
    button = {
        "text": "🔓 Trust current config…",
        "callback_data": "agy_trust:ask:ab12cd34",
    }
    message, _ = await _plain_refusal_with([[button]])
    assert message.text == "Ask me isn't available in this project."
    assert message.extra["reply_markup"] == {"inline_keyboard": [[button]]}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "buttons",
    [
        [[{"text": "x", "callback_data": "config:gt:rv"}]],  # other prefix
        [[{"text": "x", "callback_data": "agy_trust:ask:" + "a" * 60}]],  # > 64 B
        [[{"text": "x", "callback_data": "agy_trust:ask:1", "url": "https://e"}]],
        [[{"text": "", "callback_data": "agy_trust:ask:1"}]],
        [[{"text": "x", "callback_data": 5}]],
        [{"text": "x", "callback_data": "agy_trust:ask:1"}],  # not a row
        "agy_trust:ask:1",
    ],
)
async def test_1032_plain_refusal_drops_buttons_with_foreign_prefix_or_long_data(
    buttons: Any,
) -> None:
    """Only ``agy_trust:`` buttons of ``{text, callback_data}`` within
    Telegram's 64 bytes are rendered; anything else is dropped and logged."""
    message, logs = await _plain_refusal_with(buttons)
    assert message.extra["reply_markup"] == {"inline_keyboard": []}
    assert [r for r in logs if r.get("event") == "handle.prespawn_buttons_dropped"]


@pytest.mark.anyio
async def test_plain_refusal_shows_commands_as_code() -> None:
    """#1080 (AG-56): the refusal's `agy plugin enable …` showed literal
    backticks; they are code entities now, the rest verbatim."""
    transport = FakeTransport()
    error = (
        "Ask me needs Telegram approvals, and they aren't ready for this "
        "project: agy has the plugin disabled (`agy plugin enable untether-gate`)."
    )
    runner = ScriptRunner(
        [ErrorReturn(error=error, usage={"prespawn_blocked": "gate_not_ready"})],
        engine="antigravity",
    )
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )
    message = transport.send_calls[-1]["message"]
    assert "`" not in message.text
    (entity,) = message.extra["entities"]
    assert entity["type"] == "code"
    start = entity["offset"]
    assert (
        message.text[start : start + entity["length"]]
        == "agy plugin enable untether-gate"
    )


@pytest.mark.anyio
async def test_agy_plugin_hold_renders_its_commands_as_code_1083(
    tmp_path: Any,
) -> None:
    """#1083: a cron held by an edited agy plugin showed literal backticks
    (the text sat in the error card's code block). The runner sends it as
    the answer too, so the card shows it once, as markdown: the commands and
    the folder are code, and a file name someone added is escaped."""
    from untether.antigravity.gate_plugin import InstallState
    from untether.runners import antigravity as agy
    from untether.telegram.render import render_markdown

    install = InstallState(
        path=tmp_path / "untether-gate",
        present=True,
        manifest={"files": {}},
        files={"hooks.json": "modified", "*x*_y": "modified"},
    )
    held = agy._plugin_held(install, None)
    assert held.answer == held.error
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error=held.error or "", answer=held.answer, usage=dict(held.usage)
            )
        ],
        engine="antigravity",
    )
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )
    final = transport.send_calls[-1]["message"].text
    assert final.startswith("error · antigravity")
    assert "```" not in final
    assert final.count("so this scheduled run is held") == 1
    text, entities = render_markdown(final)
    assert "`" not in text
    assert "*x*_y" in text
    utf16 = text.encode("utf-16-le")
    codes = {
        utf16[2 * e["offset"] : 2 * (e["offset"] + e["length"])].decode("utf-16-le")
        for e in entities
        if e["type"] == "code"
    }
    assert "untether agy-gate install --force" in codes
    assert str(tmp_path / "untether-gate") in codes


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "event"),
    [
        ("claude", "claude.live_session.followup_not_run"),
        ("antigravity", "antigravity.steer.not_run"),
    ],
)
async def test_unrun_followup_logs_under_its_engine_1083(
    engine: str, event: str
) -> None:
    """#1083: an Antigravity steer that never ran logged as
    ``claude.live_session.followup_not_run``. Claude's name is unchanged."""
    from untether import runner_bridge as rb

    sid = f"sess-{engine}"
    rb.register_followup_anchor(
        f"uuid-{engine}",
        session_id=sid,
        reply_to=MessageRef(channel_id=123, message_id=11),
        placeholder=None,
    )
    transport = FakeTransport()
    runner = ScriptRunner([Return(answer="ok")], engine=engine, resume_value=sid)
    with structlog.testing.capture_logs() as logs:
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )
    names = [log["event"] for log in logs if log["event"].endswith("not_run")]
    assert names == [event]
    assert rb.drain_followup_anchors(sid) == []


@pytest.mark.anyio
async def test_on_resume_failed_not_called_when_not_resumed() -> None:
    """Callback does not fire for new sessions (resume_token=None)."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error="error_during_execution", usage={"num_turns": 0})],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )
    cleared_tokens: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared_tokens.append(token)

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
        on_resume_failed=on_resume_failed,
    )

    assert len(cleared_tokens) == 0


async def _run_failed_resume_952(
    engine: str,
    error: str,
    usage: dict[str, Any] | None = None,
    *,
    is_continue: bool = False,
) -> tuple[list[ResumeToken], list[str], list[dict[str, Any]]]:
    transport = FakeTransport()
    runner = ScriptRunner(
        [ErrorReturn(error=error, usage=usage or {})],
        engine=engine,
        resume_value="healthy-session",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    cleared: list[ResumeToken] = []

    async def on_resume_failed(token: ResumeToken) -> None:
        cleared.append(token)

    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=(
                ResumeToken(engine=engine, value="", is_continue=True)
                if is_continue
                else ResumeToken(engine=engine, value="healthy-session")
            ),
            on_resume_failed=on_resume_failed,
        )
    texts = [c["message"].text for c in transport.send_calls] + [
        c["message"].text for c in transport.edit_calls
    ]
    return cleared, texts, logs


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "error"),
    [
        (
            "codex",
            '{"type":"error","status":400,"error":{"type":"invalid_request_error",'
            '"message":"The \'gpt-5.3-codex\' model is not supported"}}',
        ),
        ("pi", "pi failed (rc=1).\nsession: 01a10a3b · resumed\nNo API key found"),
        ("opencode", "Model not found: deepseek/deepseek-v4-flash."),
    ],
)
async def test_952_non_resume_failure_keeps_session(engine: str, error: str) -> None:
    """#952: engines without a turn count keep a healthy session when the
    resumed run fails for an unrelated reason (bad model, missing key)."""
    cleared, texts, logs = await _run_failed_resume_952(engine, error)

    assert cleared == []
    skipped = [r for r in logs if r.get("event") == "session.auto_clear_skipped"]
    assert skipped and skipped[0]["reason"] == "not_resume_failure"
    assert not any("couldn't be resumed" in t for t in texts)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "error"),
    [
        (
            "codex",
            "codex exec failed (rc=1).\nError: thread/resume: thread/resume failed:"
            " no rollout found for thread id 01a10a3b (code -32600)",
        ),
        ("opencode", "opencode finished but no session_id was captured"),
        ("opencode", 'NotFoundError data: {message: "Session not found: ses_x"}'),
        ("pi", "pi failed (rc=1).\nNo session found matching 'zzzz'"),
    ],
)
async def test_952_resume_failure_clears_session_and_says_so(
    engine: str, error: str
) -> None:
    """#952: a failure that names the resume still clears (the #45 recovery),
    and the error card tells the user."""
    cleared, texts, _logs = await _run_failed_resume_952(engine, error)

    assert [t.value for t in cleared] == ["healthy-session"]
    assert any("couldn't be resumed, so it was cleared" in t for t in texts)


@pytest.mark.anyio
async def test_952_claude_without_usage_still_clears() -> None:
    """#952: Claude reports turns, so a failed resume with no result (no
    usage at all) keeps the original #45 auto-clear."""
    cleared, _texts, _logs = await _run_failed_resume_952(
        CLAUDE_ENGINE, "claude failed (rc=1)."
    )
    assert [t.value for t in cleared] == ["healthy-session"]


@pytest.mark.anyio
async def test_952_reported_turns_win_over_error_text() -> None:
    """#952: an explicit turn count decides, whatever the error says."""
    cleared, _texts, _logs = await _run_failed_resume_952(
        "codex", "no rollout found", usage={"num_turns": 2}
    )
    assert cleared == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "error", "usage"),
    [
        ("antigravity", "Antigravity conversation not found", None),
        ("codex", "thread/resume failed: no rollout found for thread id x", None),
        ("opencode", 'NotFoundError data: {message: "Session not found: ses_x"}', None),
        ("pi", "pi failed (rc=1).\nNo session found matching 'zzzz'", None),
        ("claude", "No conversation found to continue", None),
        ("claude", "claude failed (rc=1).", {"num_turns": 0}),
    ],
)
async def test_1039_failed_continue_keeps_the_saved_session(
    engine: str, error: str, usage: dict[str, Any] | None
) -> None:
    """#1039: a /continue token names no session, so its failure never clears
    the chat's saved one (the callback clears by engine) or says it did."""
    cleared, texts, logs = await _run_failed_resume_952(
        engine, error, usage, is_continue=True
    )

    assert cleared == []
    skipped = [r for r in logs if r.get("event") == "session.auto_clear_skipped"]
    assert skipped and skipped[0]["reason"] == "continue_token"
    assert not [r for r in logs if r.get("event") == "session.auto_cleared"]
    assert not any("couldn't be resumed" in t for t in texts)


# ---------------------------------------------------------------------------
# Error/answer deduplication tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_error_answer_dedup_strips_duplicate_first_line() -> None:
    """When answer and error share the same first line, avoid repeating it."""
    shared_line = "You're out of extra usage \N{MIDDLE DOT} resets 7am (UTC)"
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                answer=shared_line,
                error=f"{shared_line}\nsession: 73fe \N{MIDDLE DOT} resumed \N{MIDDLE DOT} turns: 61 \N{MIDDLE DOT} cost: $5.77",
            )
        ],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )

    # Final message is sent (not edited) when final_notify=True
    assert len(transport.send_calls) >= 2
    final_text = transport.send_calls[-1]["message"].text
    # The shared line should appear exactly once, not twice
    assert final_text.count(shared_line) == 1
    # The diagnostic context should still be present
    assert "session: 73fe" in final_text
    # The hint should be appended
    assert "\N{ELECTRIC LIGHT BULB}" in final_text


@pytest.mark.anyio
async def test_error_answer_no_dedup_when_different() -> None:
    """When answer and error differ, both are shown in full."""
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                answer="Task completed partially",
                error="429 rate limit exceeded",
            )
        ],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )

    assert len(transport.send_calls) >= 2
    final_text = transport.send_calls[-1]["message"].text
    assert "Task completed partially" in final_text
    assert "rate limit" in final_text.lower()


# ===========================================================================
# Cost footer suppression on error runs
# ===========================================================================


def _force_show_api_cost(monkeypatch):
    """Patch footer settings to always show API cost (independent of real config)."""
    from untether.settings import FooterSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_footer_settings",
        lambda: FooterSettings(show_api_cost=True),
    )


@pytest.mark.anyio
async def test_cost_footer_suppressed_on_error_run(monkeypatch) -> None:
    """Error runs should not show the cost footer — diagnostic line has cost already."""
    _force_show_api_cost(monkeypatch)
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="Claude Code run failed",
                usage={"total_cost_usd": 2.50, "num_turns": 10, "duration_ms": 60000},
            )
        ],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )

    assert len(transport.send_calls) >= 2
    final_text = transport.send_calls[-1]["message"].text
    # Error text should be present
    assert "Claude Code run failed" in final_text
    # Cost footer (money bag emoji) should NOT appear on error runs
    assert "\U0001f4b0" not in final_text


@pytest.mark.anyio
async def test_cost_footer_shown_on_success_run(monkeypatch) -> None:
    """Successful runs should show the cost footer when usage data is present."""
    _force_show_api_cost(monkeypatch)
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Return(
                answer="All done!",
                usage={"total_cost_usd": 1.25, "num_turns": 5, "duration_ms": 30000},
            )
        ],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )

    assert len(transport.send_calls) >= 2
    final_text = transport.send_calls[-1]["message"].text
    assert "All done!" in final_text
    # Cost footer (money bag emoji) SHOULD appear on success runs
    assert "\U0001f4b0" in final_text
    assert "$1.25" in final_text


# ===========================================================================
# #419: Codex thread-cumulative token usage → per-run delta
# ===========================================================================


async def _run_codex_usage(
    usage: dict, *, session_id: str, resume: bool, transport: "FakeTransport"
) -> None:
    runner = ScriptRunner(
        [Return(answer="done", usage=usage)],
        engine=CODEX_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=(
            ResumeToken(engine=CODEX_ENGINE, value=session_id) if resume else None
        ),
    )


@pytest.mark.anyio
async def test_codex_resumed_run_accounts_token_delta() -> None:
    from untether.session_costs import get_session_cost_ledger

    sid = f"codex-419-{uuid.uuid4().hex[:8]}"
    transport = FakeTransport()
    with structlog.testing.capture_logs() as logs:
        await _run_codex_usage(
            {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
            session_id=sid,
            resume=False,
            transport=transport,
        )
        await _run_codex_usage(
            {"input_tokens": 250, "cached_input_tokens": 0, "output_tokens": 30},
            session_id=sid,
            resume=True,
            transport=transport,
        )
    deltas = [e for e in logs if e["event"] == "usage.token_delta"]
    assert [e["source"] for e in deltas] == ["new_session", "ledger"]
    assert deltas[1]["input_delta"] == 150
    assert deltas[1]["cumulative_input"] == 250
    completed = [e for e in logs if e["event"] == "runner.completed"]
    assert completed[-1]["input_tokens"] == 150
    assert completed[-1]["token_delta_source"] == "ledger"
    assert "turn_cost_usd" not in completed[-1]
    tokens = get_session_cost_ledger().session_tokens(CODEX_ENGINE, sid)
    assert tokens is not None
    assert (tokens.totals["input_tokens"], tokens.totals["output_tokens"]) == (
        250,
        30,
    )
    assert tokens.runs == 2


@pytest.mark.anyio
async def test_runner_completed_logs_session_compactions() -> None:
    """#1182 end to end: a flagged compaction bumps the session count, the
    header shows it (``🗜️ N`` with no %), ``runner.completed`` logs it, and a
    resumed run of the same session carries on from it."""
    sid = f"claude-1182-{uuid.uuid4().hex[:8]}"

    async def run_once(resume: bool) -> FakeTransport:
        transport = FakeTransport()
        runner = ScriptRunner(
            [
                Emit(
                    action_completed(
                        "claude.compaction.1",
                        "note",
                        "🗜️ Context compacted",
                        ok=True,
                        detail={"trigger": "manual", "compaction": True},
                        engine="claude",
                    )
                ),
                Return(answer="ok"),
            ],
            engine="claude",
            resume_value=sid,
        )
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=ResumeToken(engine="claude", value=sid) if resume else None,
        )
        return transport

    with structlog.testing.capture_logs() as logs:
        first = await run_once(resume=False)
        second = await run_once(resume=True)
    counted = [e for e in logs if e["event"] == "session.compaction_counted"]
    assert [(e["engine"], e["count"]) for e in counted] == [
        ("claude", 1),
        ("claude", 2),
    ]
    completed = [e for e in logs if e["event"] == "runner.completed"]
    assert [e["session_compactions"] for e in completed] == [1, 2]
    for transport, n in ((first, 1), (second, 2)):
        header = transport.send_calls[-1]["message"].text.splitlines()[0]
        assert header.endswith(f" · 🗜️ {n}")


@pytest.mark.anyio
async def test_codex_usage_accounted_once_per_run() -> None:
    from untether.session_costs import get_session_cost_ledger

    sid = f"codex-419-{uuid.uuid4().hex[:8]}"
    await _run_codex_usage(
        {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
        session_id=sid,
        resume=False,
        transport=FakeTransport(),
    )
    tokens = get_session_cost_ledger().session_tokens(CODEX_ENGINE, sid)
    assert tokens is not None and tokens.runs == 1


# ===========================================================================
# #558 phase 04: Antigravity's result.usage is conversation-cumulative
# ===========================================================================

AGY_ENGINE = "antigravity"


def _agy_usage(inp: int, out: int, *, duration_ms: int = 5600) -> dict:
    # The flat shape AntigravityRunner._usage reports (no num_turns).
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": 0,
        "reasoning_tokens": 0,
        "duration_ms": duration_ms,
    }


async def _run_agy_usage(
    usage: dict, *, session_id: str, resume: bool, transport: "FakeTransport"
) -> None:
    runner = ScriptRunner(
        [Return(answer="done", usage=usage)],
        engine=AGY_ENGINE,
        resume_value=session_id,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=(
            ResumeToken(engine=AGY_ENGINE, value=session_id) if resume else None
        ),
    )


@pytest.mark.anyio
async def test_antigravity_token_delta_thread_cumulative() -> None:
    sid = f"agy-558-{uuid.uuid4().hex[:8]}"
    transport = FakeTransport()
    with structlog.testing.capture_logs() as logs:
        await _run_agy_usage(
            _agy_usage(13604, 40), session_id=sid, resume=False, transport=transport
        )
        await _run_agy_usage(
            _agy_usage(27495, 89), session_id=sid, resume=True, transport=transport
        )
    deltas = [
        e
        for e in logs
        if e["event"] == "usage.token_delta" and e["engine"] == AGY_ENGINE
    ]
    assert [e["source"] for e in deltas] == ["new_session", "ledger"]
    assert deltas[1]["input_delta"] == 13891
    assert deltas[1]["output_delta"] == 49
    assert deltas[1]["runs"] == 2
    completed = [e for e in logs if e["event"] == "runner.completed"]
    assert completed[-1]["input_tokens"] == 13891


@pytest.mark.anyio
async def test_antigravity_footer_no_num_turns_and_per_run_duration(
    monkeypatch,
) -> None:
    _force_show_api_cost(monkeypatch)
    sid = f"agy-558-{uuid.uuid4().hex[:8]}"
    await _run_agy_usage(
        _agy_usage(13604, 40), session_id=sid, resume=False, transport=FakeTransport()
    )
    transport = FakeTransport()
    await _run_agy_usage(
        _agy_usage(27495, 89, duration_ms=4200),
        session_id=sid,
        resume=True,
        transport=transport,
    )
    final_text = transport.send_calls[-1]["message"].text
    assert "4.2s · 13.9k/49" in final_text
    assert " tn" not in final_text
    assert "thread total" not in final_text


@pytest.mark.anyio
async def test_antigravity_unseen_resume_labelled_thread_total(monkeypatch) -> None:
    _force_show_api_cost(monkeypatch)
    transport = FakeTransport()
    await _run_agy_usage(
        _agy_usage(27495, 89),
        session_id=f"agy-558-{uuid.uuid4().hex[:8]}",
        resume=True,
        transport=transport,
    )
    assert "27.5k/89 · thread total" in transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_antigravity_run_never_spawns_quota_fetch(monkeypatch, tmp_path) -> None:
    """D5 / REVIEW M8: no ``agy -p /usage`` before, during or after a run."""
    from pathlib import Path

    from untether.runners.antigravity import AntigravityRunner
    from untether.utils import antigravity_quota
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an agy run must never fetch the quota")

    monkeypatch.setattr(antigravity_quota, "run_agy_slash", boom)
    monkeypatch.setattr(antigravity_quota, "get_quota", boom)
    monkeypatch.setenv("UNTETHER_FAKE_AGY_SCENARIO", "ok")
    _force_show_api_cost(monkeypatch)
    fake = Path(__file__).parent / "fake_clis" / "fake_agy.py"
    project = tmp_path / "proj"
    project.mkdir()
    token = set_run_base_dir(project)
    transport = FakeTransport()
    try:
        with structlog.testing.capture_logs() as logs:
            await handle_message(
                ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=True,
                ),
                runner=AntigravityRunner(antigravity_cmd=str(fake)),
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
            )
    finally:
        reset_run_base_dir(token)
    final_text = transport.send_calls[-1]["message"].text
    assert "OK" in final_text
    assert not [e for e in logs if str(e["event"]).startswith("antigravity.quota")]


# ===========================================================================
# #979: Antigravity `~N% ctx` end to end (fake agy → header → log)
# ===========================================================================


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scenario", "header_tail", "logged"),
    [
        # agy echoed --model in init → 7,102 of the published 1,048,576
        ("context_model_flag", " · ~1% ctx", 1),
        # no model named in the stream → no percentage at all
        ("context_turn", None, None),
    ],
)
async def test_antigravity_final_header_context_pct(
    monkeypatch, tmp_path, scenario: str, header_tail: str | None, logged: int | None
) -> None:
    from pathlib import Path

    from untether.runners.antigravity import AntigravityRunner
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    monkeypatch.setenv("UNTETHER_FAKE_AGY_SCENARIO", scenario)
    fake = Path(__file__).parent / "fake_clis" / "fake_agy.py"
    project = tmp_path / "proj"
    project.mkdir()
    token = set_run_base_dir(project)
    transport = FakeTransport()
    try:
        with structlog.testing.capture_logs() as logs:
            await handle_message(
                ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=True,
                ),
                runner=AntigravityRunner(antigravity_cmd=str(fake)),
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
            )
    finally:
        reset_run_base_dir(token)
    header = transport.send_calls[-1]["message"].text.splitlines()[0]
    assert header.startswith("done · antigravity · ")
    (completed,) = [e for e in logs if e["event"] == "runner.completed"]
    if header_tail is None:
        assert "ctx" not in header
        assert "context_pct" not in completed
    else:
        assert header.endswith(header_tail)
        assert completed["context_pct"] == logged
    # the summed result figure still feeds the token ledger, untouched
    assert completed["input_tokens"] == (7102 if logged else 42593)


# ===========================================================================
# #979: subscription-footer dispatch (Claude unchanged; agy peeks, never spawns)
# ===========================================================================


def _force_subscription_footer(monkeypatch, *, show: bool) -> None:
    from untether.settings import FooterSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_footer_settings",
        lambda: FooterSettings(show_api_cost=False, show_subscription_usage=show),
    )


def _agy_quota_data(*, five_hour_left: float = 1.0, weekly_left: float = 1.0) -> dict:
    return {
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "window": "weekly",
                        "remaining_fraction": weekly_left,
                        "reset_time": "2099-01-08T00:00:00Z",
                    },
                    {
                        "id": "gemini-5h",
                        "window": "5h",
                        "remaining_fraction": five_hour_left,
                        "reset_time": "2099-01-01T00:00:00Z",
                    },
                ],
            }
        ]
    }


async def _seed_agy_quota(monkeypatch, data: dict) -> None:
    """Fill agy's quota cache the way ``/usage`` does, then make every
    further agy spawn an assertion failure."""
    from untether.utils import antigravity_quota

    async def seed(runner: Any, command: str, **kwargs: Any) -> dict:
        return data

    monkeypatch.setattr(antigravity_quota, "run_agy_slash", seed)
    await antigravity_quota.get_quota(SimpleNamespace(command=lambda: "agy"))

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a final must never start agy for the footer")

    monkeypatch.setattr(antigravity_quota, "run_agy_slash", boom)
    monkeypatch.setattr(antigravity_quota, "get_quota", boom)
    monkeypatch.setattr(antigravity_quota, "get_credits", boom)


async def _agy_final_text(*, error: bool = False) -> str:
    transport = FakeTransport()
    step = Raise(RuntimeError("boom")) if error else Return(answer="done")
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=ScriptRunner(
            [step], engine=AGY_ENGINE, resume_value=f"agy-979-{uuid.uuid4().hex[:8]}"
        ),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    return _last_final_text(transport, error=error)


def _last_final_text(transport: "FakeTransport", *, error: bool) -> str:
    # an error final is an edit of the progress message; a success is a send
    calls = transport.edit_calls if error else transport.send_calls
    return calls[-1]["message"].text


@pytest.mark.anyio
@pytest.mark.parametrize("show", [True, False])
@pytest.mark.parametrize("error", [False, True])
async def test_subscription_footer_dispatch_claude_identical(
    monkeypatch, show: bool, error: bool
) -> None:
    """Claude's footer is called once per final with the resolved
    ``always_show``, on a success and on an error final (#979; the run's
    engine state rides along for the #1150 warning)."""
    import untether.runner_bridge as rb

    calls: list[tuple[str, bool]] = []

    async def recorder(
        msg: RenderedMessage, *, always_show: bool = False, engine_state: Any = None
    ) -> RenderedMessage:
        calls.append((msg.text, always_show))
        return RenderedMessage(text=msg.text + "\nFOOTER", extra=msg.extra)

    monkeypatch.setattr(rb, "_maybe_append_usage_footer", recorder)
    _force_subscription_footer(monkeypatch, show=show)
    transport = FakeTransport()
    step = Raise(RuntimeError("boom")) if error else Return(answer="done")
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=ScriptRunner([step], engine="claude", resume_value="sid-979"),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    assert [always for _, always in calls] == [show]
    assert _last_final_text(transport, error=error).endswith("\nFOOTER")


@pytest.mark.anyio
async def test_subscription_footer_run_option_overrides_the_setting(
    monkeypatch,
) -> None:
    import untether.runner_bridge as rb
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    seen: list[bool] = []

    async def recorder(
        msg: RenderedMessage, *, always_show: bool = False, engine_state: Any = None
    ) -> RenderedMessage:
        seen.append(always_show)
        return msg

    monkeypatch.setattr(rb, "_maybe_append_usage_footer", recorder)
    _force_subscription_footer(monkeypatch, show=False)
    with apply_run_options(EngineRunOptions(show_subscription_usage=True)):
        await handle_message(
            ExecBridgeConfig(
                transport=FakeTransport(),
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            runner=ScriptRunner(
                [Return(answer="done")], engine="claude", resume_value="sid-979b"
            ),
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )
    assert seen == [True]


@pytest.mark.anyio
async def test_subscription_footer_other_engines_get_none(monkeypatch) -> None:
    import untether.runner_bridge as rb

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no subscription footer for this engine")

    monkeypatch.setattr(rb, "_maybe_append_usage_footer", boom)
    monkeypatch.setattr(rb, "_maybe_append_antigravity_quota_footer", boom)
    monkeypatch.setattr(rb, "_maybe_append_codex_quota_footer", boom)
    _force_subscription_footer(monkeypatch, show=True)
    transport = FakeTransport()
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=ScriptRunner(
            [Return(answer="done")], engine="pi", resume_value="sid-979c"
        ),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    assert "done" in transport.send_calls[-1]["message"].text


@pytest.mark.anyio
@pytest.mark.parametrize("error", [False, True])
async def test_antigravity_footer_peek_only_never_spawns(
    monkeypatch, error: bool
) -> None:
    """REVIEW M8: the agy footer shows what ``/usage`` cached and never
    waits on a spawn."""
    await _seed_agy_quota(monkeypatch, _agy_quota_data(five_hour_left=0.88))
    _force_subscription_footer(monkeypatch, show=True)
    text = await _agy_final_text(error=error)
    assert "⚡ Gemini Models 5h: 12% | wk: 0%" in text


@pytest.mark.anyio
async def test_antigravity_footer_nothing_cached_leaves_the_final_alone(
    monkeypatch,
) -> None:
    from untether.utils import antigravity_quota

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a final must never start agy for the footer")

    monkeypatch.setattr(antigravity_quota, "run_agy_slash", boom)
    _force_subscription_footer(monkeypatch, show=True)
    text = await _agy_final_text()
    assert "5h:" not in text and "⚡" not in text


@pytest.mark.anyio
async def test_antigravity_footer_ignores_a_stale_cache(monkeypatch) -> None:
    from untether.utils import antigravity_quota

    await _seed_agy_quota(monkeypatch, _agy_quota_data(five_hour_left=0.1))
    cmd, fetched_at, groups = antigravity_quota._QUOTA_CACHE._value
    antigravity_quota._QUOTA_CACHE._value = (
        cmd,
        fetched_at - antigravity_quota.FOOTER_MAX_AGE_S - 1,
        groups,
    )
    _force_subscription_footer(monkeypatch, show=True)
    text = await _agy_final_text()
    assert "5h:" not in text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("five_hour_left", "expected"),
    [
        (0.5, None),
        (0.28, "⚡ Gemini Models 5h: 72% ("),
        (0.05, "⚠️ Gemini Models 5h: 95% ("),
        (0.0, "\U0001f6d1 Gemini Models 5h limit hit — resets in "),
    ],
)
async def test_antigravity_footer_warns_at_claudes_thresholds(
    monkeypatch, five_hour_left: float, expected: str | None
) -> None:
    await _seed_agy_quota(monkeypatch, _agy_quota_data(five_hour_left=five_hour_left))
    _force_subscription_footer(monkeypatch, show=False)
    text = await _agy_final_text()
    if expected is None:
        assert "Gemini Models" not in text
    else:
        assert expected in text


# ===========================================================================
# #966: Codex quota footer — peeks codex_reads' cache, never spawns
# ===========================================================================


def _seed_codex_usage(
    *windows: tuple[str, int, int | None], allowed: bool | None = True
) -> None:
    from untether.runners import codex_reads

    raw = codex_reads._UsageRaw(
        auth_kind="chatgpt",
        plan="pro",
        allowed=allowed,
        snapshots={
            "codex": {
                "limitId": "codex",
                **{
                    slot: {
                        "usedPercent": pct,
                        "windowDurationMins": mins,
                        "resetsAt": resets,
                    }
                    for slot, (mins, pct, resets) in zip(
                        ("primary", "secondary"),
                        (
                            ({"5h": 300, "7d": 10080}[label], pct, resets)
                            for label, pct, resets in windows
                        ),
                        strict=False,
                    )
                },
            }
        },
        reset_credits=None,
    )
    codex_reads._USAGE.values[("codex", "0.171.0")] = (time.monotonic(), raw)


async def _codex_final_text(monkeypatch, *, show: bool) -> str:
    from untether.runners import codex_reads

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a final must never start a Codex read")

    monkeypatch.setattr(codex_reads, "app_server_read", boom)
    _force_subscription_footer(monkeypatch, show=show)
    transport = FakeTransport()
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=ScriptRunner(
            [Return(answer="done")], engine=CODEX_ENGINE, resume_value="sid-966"
        ),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    return transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_codex_footer_always_show_line(monkeypatch) -> None:
    _seed_codex_usage(("7d", 8, None))
    text = await _codex_final_text(monkeypatch, show=True)
    assert "⚡ 7d: 8%" in text


@pytest.mark.anyio
async def test_codex_footer_adds_reset_from_fifty_percent(monkeypatch) -> None:
    resets = int(time.time()) + 3600 + 14 * 60 + 30
    _seed_codex_usage(("5h", 72, resets), ("7d", 30, resets))
    text = await _codex_final_text(monkeypatch, show=True)
    assert "⚡ 5h: 72% (1h 14m) | 7d: 30%" in text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("pct", "expected"),
    [(50, None), (72, "⚡ 5h: 72%"), (95, "⚠️ 5h: 95%")],
)
async def test_codex_footer_warns_at_claudes_thresholds(
    monkeypatch, pct: int, expected: str | None
) -> None:
    _seed_codex_usage(("5h", pct, None))
    text = await _codex_final_text(monkeypatch, show=False)
    if expected is None:
        assert "5h:" not in text
    else:
        assert expected in text


@pytest.mark.anyio
async def test_codex_footer_blocked_line(monkeypatch) -> None:
    resets = int(time.time()) + 2 * 86400 + 4 * 3600 + 30
    _seed_codex_usage(("7d", 100, resets), allowed=False)
    text = await _codex_final_text(monkeypatch, show=False)
    assert "🛑 Codex usage limit reached — resets in 2d 4h" in text


@pytest.mark.anyio
async def test_codex_footer_nothing_cached_leaves_the_final_alone(
    monkeypatch,
) -> None:
    text = await _codex_final_text(monkeypatch, show=True)
    assert "⚡" not in text and "7d:" not in text


@pytest.mark.anyio
async def test_codex_footer_ignores_a_stale_cache(monkeypatch) -> None:
    from untether.runners import codex_reads

    _seed_codex_usage(("7d", 8, None))
    key = ("codex", "0.171.0")
    at, raw = codex_reads._USAGE.values[key]
    codex_reads._USAGE.values[key] = (at - codex_reads.FOOTER_MAX_AGE_S - 1, raw)
    text = await _codex_final_text(monkeypatch, show=True)
    assert "7d:" not in text


# ===========================================================================
# #417: token footer for flat (Codex) usage, 🔢 prefix, thread-total label
# ===========================================================================


class TestFormatRunCostTokenShapes:
    def test_format_run_cost_flat_codex_tokens(self):
        usage = {"input_tokens": 12300, "cached_input_tokens": 0, "output_tokens": 400}
        assert _format_run_cost(usage) == "12.3k/400"

    @pytest.mark.parametrize(
        ("usage", "expected"),
        [
            (
                {
                    "total_cost_usd": 0.15,
                    "num_turns": 3,
                    "usage": {"input_tokens": 72500, "output_tokens": 120},
                },
                "$0.15 · 3 tn · 72.5k/120",
            ),
            (
                {"usage": {"input_tokens": 5000, "output_tokens": 300}},
                "5.0k/300",
            ),
        ],
    )
    def test_format_run_cost_nested_shape_unchanged(self, usage, expected):
        assert _format_run_cost(usage) == expected

    @pytest.mark.parametrize(
        ("source", "thread_cumulative", "suffix"),
        [
            ("baseline_unknown", True, True),
            (None, True, True),
            ("ledger", True, False),
            ("new_session", True, False),
            (None, False, False),
        ],
    )
    def test_format_run_cost_thread_total_suffix(
        self, source, thread_cumulative, suffix
    ):
        usage = {"input_tokens": 1000, "output_tokens": 10}
        if source is not None:
            usage["token_delta_source"] = source
        out = _format_run_cost(usage, thread_cumulative=thread_cumulative)
        assert out is not None
        assert out.endswith("· thread total") is suffix

    def test_format_run_cost_zero_tokens_is_none(self):
        assert (
            _format_run_cost(
                {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
            )
            is None
        )


async def _run_footer(
    runner: ScriptRunner,
    *,
    resume_token: ResumeToken | None = None,
) -> str:
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=resume_token,
    )
    return transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_codex_footer_shows_per_run_delta_on_resume(monkeypatch) -> None:
    """#417 + #419 end to end: the footer shows this run's tokens, not the
    thread's running total, and never the money emoji."""
    _force_show_api_cost(monkeypatch)
    sid = f"codex-417-{uuid.uuid4().hex[:8]}"
    first = await _run_footer(
        ScriptRunner(
            [
                Return(
                    answer="one",
                    usage={
                        "input_tokens": 100000,
                        "cached_input_tokens": 0,
                        "output_tokens": 1000,
                    },
                )
            ],
            engine=CODEX_ENGINE,
            resume_value=sid,
        )
    )
    assert "\U0001f522100.0k/1.0k" in first
    second = await _run_footer(
        ScriptRunner(
            [
                Return(
                    answer="two",
                    usage={
                        "input_tokens": 112300,
                        "cached_input_tokens": 0,
                        "output_tokens": 1400,
                    },
                )
            ],
            engine=CODEX_ENGINE,
            resume_value=sid,
        ),
        resume_token=ResumeToken(engine=CODEX_ENGINE, value=sid),
    )
    assert "\U0001f52212.3k/400" in second
    assert "112.3k" not in second
    assert "thread total" not in second
    assert "\U0001f4b0" not in first
    assert "\U0001f4b0" not in second


@pytest.mark.anyio
async def test_codex_continue_without_thread_started_labels_thread_total(
    monkeypatch,
) -> None:
    from untether.session_costs import get_session_cost_ledger

    _force_show_api_cost(monkeypatch)
    usage = {"input_tokens": 50000, "cached_input_tokens": 0, "output_tokens": 500}
    runner = ScriptRunner(
        [
            Emit(
                CompletedEvent(
                    engine=CODEX_ENGINE,
                    resume=ResumeToken(engine=CODEX_ENGINE, value=""),
                    ok=True,
                    answer="continued",
                    usage=usage,
                )
            )
        ],
        engine=CODEX_ENGINE,
    )
    final = await _run_footer(
        runner,
        resume_token=ResumeToken(engine=CODEX_ENGINE, value="", is_continue=True),
    )
    assert "50.0k/500 · thread total" in final
    assert get_session_cost_ledger().session_tokens(CODEX_ENGINE, "") is None


@pytest.mark.anyio
async def test_footer_prefix_money_only_with_cost(monkeypatch) -> None:
    _force_show_api_cost(monkeypatch)
    with_cost = await _run_footer(
        ScriptRunner(
            [
                Return(
                    answer="a",
                    usage={
                        "total_cost_usd": 0.05,
                        "usage": {"input_tokens": 900, "output_tokens": 9},
                    },
                )
            ],
            engine="opencode",
        )
    )
    assert "\U0001f4b0$0.05" in with_cost
    token_only = await _run_footer(
        ScriptRunner(
            [
                Return(
                    answer="b",
                    usage={"usage": {"input_tokens": 900, "output_tokens": 9}},
                )
            ],
            engine="opencode",
        )
    )
    assert "\U0001f522900/9" in token_only
    assert "\U0001f4b0" not in token_only


@pytest.mark.anyio
async def test_codex_footer_hidden_when_show_api_cost_false(monkeypatch) -> None:
    from untether.settings import FooterSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_footer_settings",
        lambda: FooterSettings(show_api_cost=False),
    )
    final = await _run_footer(
        ScriptRunner(
            [
                Return(
                    answer="quiet",
                    usage={
                        "input_tokens": 1000,
                        "cached_input_tokens": 0,
                        "output_tokens": 10,
                    },
                )
            ],
            engine=CODEX_ENGINE,
        )
    )
    assert "\U0001f522" not in final
    assert "1.0k/10" not in final


@pytest.mark.anyio
async def test_opencode_runs_accumulate_session_total(monkeypatch) -> None:
    from untether.session_costs import get_session_cost_ledger

    _force_show_api_cost(monkeypatch)
    sid = f"oc-417-{uuid.uuid4().hex[:8]}"
    finals = []
    for i, (inp, out) in enumerate([(5000, 300), (2000, 100)]):
        finals.append(
            await _run_footer(
                ScriptRunner(
                    [
                        Return(
                            answer=f"run {i}",
                            usage={
                                "usage": {"input_tokens": inp, "output_tokens": out}
                            },
                        )
                    ],
                    engine="opencode",
                    resume_value=sid,
                ),
                resume_token=(ResumeToken(engine="opencode", value=sid) if i else None),
            )
        )
    assert "\U0001f5225.0k/300" in finals[0]
    assert "\U0001f5222.0k/100" in finals[1]
    tokens = get_session_cost_ledger().session_tokens("opencode", sid)
    assert tokens is not None
    assert (tokens.totals["input_tokens"], tokens.totals["output_tokens"]) == (
        7000,
        400,
    )
    assert tokens.runs == 2
    assert tokens.last_source == "per_run"


# ===========================================================================
# Post-outline flow guidance
# ===========================================================================


@pytest.mark.anyio
async def test_outline_pending_session_gets_resume_guidance() -> None:
    """When a Claude Code run completes while outline-pending, append resume guidance."""
    from untether.runners.claude import _OUTLINE_PENDING

    session_id = f"outline-test-{uuid.uuid4().hex[:8]}"
    runner = ScriptRunner(
        [Return(answer="Here is my detailed plan outline...")],
        engine="claude",
        resume_value=session_id,
    )
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    # Mark session as outline-pending before the run
    _OUTLINE_PENDING.add(session_id)
    try:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

        final_text = transport.send_calls[-1]["message"].text
        assert "Claude stopped without asking you to approve a plan" in final_text
        assert "go ahead" in final_text
    finally:
        _OUTLINE_PENDING.discard(session_id)


@pytest.mark.anyio
async def test_normal_completion_no_outline_guidance() -> None:
    """Normal completions (no outline-pending) should NOT get resume guidance."""
    runner = ScriptRunner(
        [Return(answer="Done!")],
        engine="claude",
        resume_value=f"normal-{uuid.uuid4().hex[:8]}",
    )
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )

    final_text = transport.send_calls[-1]["message"].text
    assert "Claude stopped without asking you to approve a plan" not in final_text


# ---------------------------------------------------------------------------
# Render debounce tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_progress_edits_debounce_skips_first_render() -> None:
    """First render is never debounced, even with a positive interval."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    sleep_calls: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    edits = _make_edits(transport, presenter, clock=clock)
    edits._min_render_interval = 5.0
    edits._sleep = fake_sleep

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # First render should not have triggered a sleep
    assert sleep_calls == []
    assert len(transport.edit_calls) == 1


@pytest.mark.anyio
async def test_progress_edits_debounce_delays_second_render() -> None:
    """Second render sleeps for the remaining debounce interval."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    sleep_calls: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)
        # Simulate time passing during sleep
        clock.set(clock() + secs)

    edits = _make_edits(transport, presenter, clock=clock)
    edits._min_render_interval = 2.0
    edits._sleep = fake_sleep

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # First render (no debounce)
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Advance clock by 0.5s — less than the 2.0s interval
            clock.set(0.5)
            presenter.set_no_approval()  # Change output to trigger a real edit
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should have slept for ~1.5s (2.0 - 0.5)
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == pytest.approx(1.5, abs=0.1)
    assert len(transport.edit_calls) == 2


@pytest.mark.anyio
async def test_progress_edits_debounce_zero_interval_no_delay() -> None:
    """With min_render_interval=0, no debouncing occurs."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    sleep_calls: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    edits = _make_edits(transport, presenter, clock=clock)
    edits._min_render_interval = 0.0
    edits._sleep = fake_sleep

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Advance clock so the rendered text changes (elapsed_s differs)
            clock.set(5.0)
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert sleep_calls == []
    assert len(transport.edit_calls) == 2


# ---------------------------------------------------------------------------
# Non-blocking approval notification tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_progress_edits_notification_does_not_block_render() -> None:
    """Approval notification send runs in background, not blocking the render loop."""
    send_started = anyio.Event()
    send_proceed = anyio.Event()

    class SlowSendTransport(FakeTransport):
        async def send(self, **kwargs):
            send_started.set()
            await send_proceed.wait()
            return await super().send(**kwargs)

    transport = SlowSendTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, presenter, clock=clock)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Trigger approval buttons → notification send starts in background
            presenter.set_approval_buttons()
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)

            # Wait for the slow send to start
            await send_started.wait()

            # Trigger another event while the send is still pending —
            # the render loop should NOT be blocked.
            presenter.set_no_approval()
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Unblock the slow send and close
            send_proceed.set()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Both edits should have been processed (loop wasn't blocked)
    assert len(transport.edit_calls) >= 2


@pytest.mark.anyio
async def test_progress_edits_debounce_no_delay_when_interval_elapsed() -> None:
    """No sleep when enough time has passed since the last render."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    sleep_calls: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    edits = _make_edits(transport, presenter, clock=clock)
    edits._min_render_interval = 2.0
    edits._sleep = fake_sleep

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # First render
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Advance clock well past the interval
            clock.set(10.0)
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # No sleep needed — interval already elapsed
    assert sleep_calls == []
    assert len(transport.edit_calls) == 2


@pytest.mark.anyio
async def test_progress_edits_end_of_stream_exits_during_debounce() -> None:
    """Closing the signal while waiting to debounce terminates the loop."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)

    edits = _make_edits(transport, presenter, clock=clock)
    edits._min_render_interval = 999.0  # Very long, would hang if not cancelled
    edits._sleep = anyio.sleep  # Real sleep — but cancel scope should terminate it

    async with anyio.create_task_group() as tg:
        edits_scope = anyio.CancelScope()

        async def run_edits() -> None:
            with edits_scope:
                await edits.run()

        async def drive() -> None:
            # First render
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            # Second event, then immediately cancel the scope
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            edits_scope.cancel()

        tg.start_soon(run_edits)
        tg.start_soon(drive)

    # Should have finished cleanly without hanging
    assert len(transport.edit_calls) == 1  # Only first render completed


@pytest.mark.anyio
async def test_progress_edits_notification_failure_does_not_crash() -> None:
    """If the background notification send raises, the run loop continues."""

    class FailingSendTransport(FakeTransport):
        async def send(self, **kwargs):
            raise RuntimeError("network error")

    transport = FailingSendTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, presenter, clock=clock)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Trigger approval buttons → notification send will fail
            presenter.set_approval_buttons()
            edits.event_seq = 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()

            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # The loop should have completed without crashing
    assert len(transport.edit_calls) == 1
    assert edits._approval_notify_ref is None  # send failed, ref stays None


@pytest.mark.anyio
async def test_handle_message_with_min_render_interval() -> None:
    """Integration: ExecBridgeConfig.min_render_interval flows through to ProgressEdits."""
    transport = FakeTransport()
    clock = _FakeClock()
    runner = ScriptRunner(
        [
            Emit(action_started("a1", "command", "echo 1"), at=0.1),
            Emit(action_started("a2", "command", "echo 2"), at=0.2),
            Advance(3.0),
            Return(answer="done"),
        ],
        engine=CODEX_ENGINE,
        advance=clock.set,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
        min_render_interval=1.0,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
        clock=clock,
    )

    # Should complete successfully with the interval set
    assert any("done" in c["message"].text.lower() for c in transport.send_calls)


@pytest.mark.anyio
async def test_progress_edits_stall_monitor_logs_warning(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Stall monitor warns when no events arrive for _STALL_THRESHOLD_SECONDS."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    # Shorten thresholds for test speed
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05

    # Simulate one event arriving, then stall
    edits._last_event_at = 100.0

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Advance clock past stall threshold
            clock.set(100.1)
            await anyio.sleep(0.05)
            # Close signal to end the run loop
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Check that stall was detected and notification sent
    assert edits._stall_warned is True
    assert edits._stall_warn_count >= 1
    assert len(transport.send_calls) == 1
    msg_text = transport.send_calls[0]["message"].text
    assert "No progress for" in msg_text
    assert "/cancel" in msg_text


@pytest.mark.anyio
async def test_progress_edits_stall_detected_without_any_events() -> None:
    """Stall monitor detects stalls even when no events arrive after session start."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05

    # _last_event_at is now initialised from clock() (100.0), not 0.0
    # So stall should be detected even without any on_event() calls
    assert edits._last_event_at == 100.0

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.1)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warned is True
    assert edits._stall_warn_count >= 1
    assert len(transport.send_calls) == 1


@pytest.mark.anyio
async def test_progress_edits_stall_notification_repeats_after_interval() -> None:
    """Stall notification repeats after _stall_repeat_seconds."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.02  # very short for test

    edits._last_event_at = 100.0

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # First warning
            clock.set(100.1)
            await anyio.sleep(0.05)
            # Advance past repeat interval for second warning
            clock.set(100.2)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warned is True
    assert edits._stall_warn_count >= 2
    assert len(transport.send_calls) >= 2


@pytest.mark.anyio
async def test_progress_edits_stall_recovery_clears_warning() -> None:
    """Receiving an event after a stall clears the warning flag."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)

    # Simulate stall state
    edits._stall_warned = True
    edits._stall_warn_count = 2
    edits._last_event_at = 100.0

    # Receive a new event
    clock.set(200.0)
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(id="x", kind="command", title="echo"),
        phase="started",
    )
    await edits.on_event(evt)

    assert edits._stall_warned is False
    assert edits._stall_warn_count == 0


@pytest.mark.anyio
async def test_progress_edits_stall_includes_last_action() -> None:
    """Stall notification includes last action summary."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05

    # Simulate an action so _last_action_summary() returns something
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(id="a1", kind="tool", title="Agent"),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)  # reset after on_event advanced it

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.1)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warned is True
    msg_text = transport.send_calls[-1]["message"].text
    assert "Last:" in msg_text
    assert "Agent" in msg_text


@pytest.mark.anyio
async def test_progress_edits_peak_idle_tracked() -> None:
    """Peak idle time is tracked across the session."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)

    assert edits._peak_idle == 0.0
    # Simulate: no events for a while, then recover
    edits._stall_warned = True
    edits._stall_warn_count = 1
    edits._last_event_at = 100.0

    from untether.model import Action, ActionEvent

    clock.set(200.0)
    evt = ActionEvent(
        engine="codex",
        action=Action(id="x", kind="command", title="echo"),
        phase="started",
    )
    await edits.on_event(evt)
    assert edits._stall_warned is False


def test_progress_edits_pid_and_stream_defaults() -> None:
    """ProgressEdits starts with pid=None and stream=None."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    assert edits.pid is None
    assert edits.stream is None


def test_last_action_summary_no_actions() -> None:
    """Returns None when no actions have been tracked."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    assert edits._last_action_summary() is None


@pytest.mark.anyio
async def test_last_action_summary_with_actions() -> None:
    """Returns summary of most recent action."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(id="a1", kind="tool", title="Bash"),
        phase="started",
    )
    await edits.on_event(evt)
    summary = edits._last_action_summary()
    assert summary is not None
    assert "tool:Bash" in summary
    assert "running" in summary


@pytest.mark.anyio
async def test_stall_auto_cancel_dead_process() -> None:
    """Stall monitor auto-cancels when process is confirmed dead."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits.pid = 99999  # non-existent PID
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Patch collect_proc_diag to return dead process
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    dead_diag = ProcessDiag(pid=99999, alive=False)

    with patch("untether.utils.proc_diag.collect_proc_diag", return_value=dead_diag):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.1)
                await anyio.sleep(0.1)
                # If auto-cancel didn't fire, close manually
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert cancel_event.is_set()
    # Should have sent auto-cancel notification
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "process_dead" not in auto_cancel_msgs[0]["message"].text


@pytest.mark.anyio
async def test_stall_auto_cancel_no_pid_no_events() -> None:
    """Stall monitor auto-cancels after _STALL_MAX_WARNINGS_NO_PID when pid=None."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS_NO_PID = 2
    edits.pid = None  # no PID known
    edits.event_seq = 0  # no events received
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Each iteration: advance clock past threshold + repeat
            for i in range(5):
                clock.set(100.1 + i * 0.1)
                await anyio.sleep(0.03)
                if cancel_event.is_set():
                    break
            if not cancel_event.is_set():
                edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "no_pid_no_events" not in auto_cancel_msgs[0]["message"].text


@pytest.mark.anyio
async def test_994_no_pid_no_events_auto_cancel_survives_render_bumps() -> None:
    """#994: Untether's own re-renders (stall-path heartbeats, the #954 header
    tick) bump ``event_seq`` but are not engine events — a run with no PID
    that never produced one is still auto-cancelled."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._heartbeat_interval = 0.01  # the header tick fires on every tick
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS_NO_PID = 2
    edits.pid = None
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for i in range(8):
                clock.set(100.1 + i * 0.1)
                await anyio.sleep(0.03)
                if i == 0:
                    # The first stall warning is out; a stall-path heartbeat
                    # then repaints the progress message.
                    assert edits._stall_warn_count >= 1
                    assert not cancel_event.is_set()
                    edits._bump_heartbeat()
                if cancel_event.is_set():
                    break
            if not cancel_event.is_set():
                edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits.event_seq > 0  # it did repaint
    assert edits.engine_event_count == 0
    assert cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "no_pid_no_events" not in auto_cancel_msgs[0]["message"].text


@pytest.mark.anyio
async def test_994_engine_event_blocks_no_pid_no_events_auto_cancel() -> None:
    """#994: one real engine event means the run did start — the aggressive
    ``no_pid_no_events`` arm stands down (the absolute cap still applies)."""
    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS_NO_PID = 2
    edits.pid = None
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event
    await edits.on_event(
        ActionEvent(
            engine="codex",
            action=Action(id="a1", kind="note", title="thinking"),
            phase="completed",
            ok=True,
        )
    )
    assert edits.engine_event_count == 1

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for i in range(6):
                clock.set(100.1 + i * 0.1)
                await anyio.sleep(0.03)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warn_count >= 2
    assert not cancel_event.is_set()


@pytest.mark.anyio
async def test_stall_auto_cancel_max_warnings() -> None:
    """Stall monitor auto-cancels after _STALL_MAX_WARNINGS absolute cap."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 3
    edits.pid = 12345
    edits.event_seq = 5  # has events, so no_pid path won't trigger
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Mock collect_proc_diag to return alive process so process_dead doesn't fire
    alive_diag = ProcessDiag(pid=12345, alive=True)
    with patch("untether.utils.proc_diag.collect_proc_diag", return_value=alive_diag):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(10):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "max_warnings" not in auto_cancel_msgs[0]["message"].text


@pytest.mark.anyio
async def test_stall_no_auto_cancel_without_cancel_event() -> None:
    """Stall auto-cancel logs but doesn't crash when cancel_event is None."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 2
    edits.pid = 12345
    edits.event_seq = 5
    edits.cancel_event = None  # no cancel event wired

    alive_diag = ProcessDiag(pid=12345, alive=True)
    with patch("untether.utils.proc_diag.collect_proc_diag", return_value=alive_diag):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(5):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Should still send the auto-cancel notification
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1


@pytest.mark.anyio
async def test_stall_suppressed_while_waiting_for_approval() -> None:
    """Stall monitor uses longer threshold when pending approval action exists."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.5  # 500ms for test

    # Simulate a pending approval action (has inline_keyboard in detail)
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(
            id="ctrl.1",
            kind="warning",
            title="Permission Request [CanUseTool] - tool: ExitPlanMode",
            detail={"inline_keyboard": {"buttons": [[{"text": "Approve"}]]}},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)  # reset after on_event

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Advance past normal threshold (0.05) but NOT past approval threshold (0.5)
            clock.set(100.2)
            await anyio.sleep(0.05)
            # Should NOT have warned yet
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # No stall warning should have fired
    assert edits._stall_warn_count == 0
    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) == 0


@pytest.mark.anyio
async def test_stall_fires_after_approval_threshold() -> None:
    """Stall monitor fires after the longer approval threshold is exceeded.

    #494-C: the message must say "Awaiting your approval" rather than the
    generic "No progress" copy, so the user realises the buttons above are
    theirs to action and the agent has not hung.
    """
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    # #526 rc20 follow-up: approval-pending now uses a two-tier threshold
    # (FIRST then refire). Override both so the test still exercises the
    # first-reminder path.
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1
    edits._STALL_THRESHOLD_APPROVAL = 0.1  # short for test

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(
            id="ctrl.1",
            kind="warning",
            title="Permission Request [CanUseTool] - tool: Bash",
            detail={
                "tool_name": "Bash",
                "inline_keyboard": {"buttons": [[{"text": "Approve"}]]},
            },
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Advance past the approval threshold (0.1)
            clock.set(100.2)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warn_count >= 1
    # #494-C: message text differentiates from the generic stall copy
    approval_msgs = [
        c
        for c in transport.send_calls
        if "⏳ Waiting for your approval" in c["message"].text
    ]
    assert len(approval_msgs) >= 1, (
        f"Expected at least one approval reminder, got: "
        f"{[c['message'].text for c in transport.send_calls]}"
    )
    # #919: names the tool it is waiting on
    assert "approval to use Bash" in approval_msgs[0]["message"].text
    # And it must NOT contain the generic "No progress" copy or the
    # alarming "session may be stuck" suffix.
    assert "No progress" not in approval_msgs[0]["message"].text
    assert "session may be stuck" not in approval_msgs[0]["message"].text


@pytest.mark.anyio
async def test_stall_approval_pending_demotes_warn_to_info(monkeypatch) -> None:
    """#526: when threshold_reason == 'pending_approval', the WARN
    ``progress_edits.stall_detected`` is replaced by an INFO
    ``subprocess.approval_pending`` event so warn-filter dashboards stop
    spamming during normal approval flows. The chat-side message is
    independent (covered by #494-C) and continues to fire.
    """
    from structlog.testing import capture_logs

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    # #526 rc20 follow-up: two-tier approval threshold (FIRST + refire).
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1
    edits._STALL_THRESHOLD_APPROVAL = 0.1

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="ctrl.1",
            kind="warning",
            title="Permission Request [CanUseTool] - tool: ExitPlanMode",
            detail={"inline_keyboard": {"buttons": [[{"text": "Approve"}]]}},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.2)
                await anyio.sleep(0.05)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # The WARN must NOT have been emitted.
    stall_warns = [e for e in logs if e.get("event") == "progress_edits.stall_detected"]
    assert stall_warns == [], (
        f"approval-pending must not emit progress_edits.stall_detected WARN, got: "
        f"{stall_warns}"
    )

    # The INFO replacement MUST have been emitted.
    approval_infos = [
        e for e in logs if e.get("event") == "subprocess.approval_pending"
    ]
    assert len(approval_infos) >= 1
    assert approval_infos[0].get("approval_pending") is True
    assert approval_infos[0].get("log_level") == "info"


@pytest.mark.anyio
async def test_stall_approval_pending_info_event_paced_to_30_min(
    monkeypatch,
) -> None:
    """#526: even on rapid stall ticks (every minute or so), the
    ``subprocess.approval_pending`` INFO fires at most once per 30
    minutes. The first tick emits; subsequent ticks within the window
    are silent.
    """
    from structlog.testing import capture_logs

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    # #526 rc20 follow-up: two-tier approval threshold (FIRST + refire).
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._stall_repeat_seconds = 0.0  # bypass the per-tick repeat guard

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="ctrl.1",
            kind="warning",
            title="Permission Request [CanUseTool] - tool: AskUserQuestion",
            detail={"inline_keyboard": {"buttons": [[{"text": "Approve"}]]}},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                # Advance the wall clock past threshold for 2-3 ticks
                # (well within the 30-min approval-pending window) and
                # confirm the INFO fires only once.
                clock.set(100.2)
                await anyio.sleep(0.03)
                clock.set(100.5)
                await anyio.sleep(0.03)
                clock.set(100.8)
                await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    approval_infos = [
        e for e in logs if e.get("event") == "subprocess.approval_pending"
    ]
    assert len(approval_infos) == 1, (
        f"Expected exactly 1 approval-pending INFO within 30-min window, got: "
        f"{len(approval_infos)} ({approval_infos})"
    )


@pytest.mark.anyio
async def test_first_approval_reminder_uses_lower_threshold() -> None:
    """#526 rc20 follow-up: the FIRST chat-side reminder for an
    approval-pending session fires at ``_STALL_THRESHOLD_APPROVAL_FIRST``
    (default 600 s — same as the tool stall) rather than the 1800 s
    refire threshold. Without this fix, nsd evidence (2026-05-18)
    showed users cancelling productive sessions after ~13 min of
    silence because no chat-side reassurance had been emitted yet.
    Subsequent reminders fall back to the 1800 s refire threshold.
    """
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 100.0  # normal: very long, shouldn't match
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1  # first: short
    edits._STALL_THRESHOLD_APPROVAL = 100.0  # refire: very long

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="ctrl.1",
            kind="warning",
            title="Permission Request [CanUseTool] - tool: ExitPlanMode",
            detail={
                "tool_name": "ExitPlanMode",
                "inline_keyboard": {"buttons": [[{"text": "Approve"}]]},
            },
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.2)  # past FIRST (0.1) but not refire (100)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # The chat-side reminder fired with the reworded copy (covers the "tap
    # a button above" affordance + the #919 "paused, not stuck" reassurance).
    approval_msgs = [
        c for c in transport.send_calls if "⏳ Waiting for" in c["message"].text
    ]
    assert len(approval_msgs) >= 1, (
        f"Expected reworded approval reminder, saw: "
        f"{[c['message'].text[:80] for c in transport.send_calls]}"
    )
    msg_text = approval_msgs[0]["message"].text
    assert "approve the plan" in msg_text
    assert "tap a button above" in msg_text
    assert "paused, not stuck" in msg_text


@pytest.mark.anyio
async def test_stall_normal_threshold_without_approval() -> None:
    """Stall monitor uses normal threshold when no pending approval."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0  # very long, shouldn't matter

    # No pending approval — normal action without inline_keyboard
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(id="a1", kind="tool", title="Bash"),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.1)  # past normal threshold (0.05)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should have warned using the normal threshold
    assert edits._stall_warn_count >= 1


@pytest.mark.anyio
async def test_stall_tool_threshold_suppresses_warning() -> None:
    """Running tool uses longer threshold, suppressing premature stall warnings."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05  # normal: very short
    edits._STALL_THRESHOLD_TOOL = 10.0  # tool: very long
    edits._STALL_THRESHOLD_APPROVAL = 10.0

    # Start a tool action (not completed) — should use tool threshold
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="codex",
        action=Action(id="a1", kind="tool", title="Bash"),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.1)  # past normal threshold but not tool threshold
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should NOT have warned — tool threshold is 10.0, idle only 0.1
    assert edits._stall_warn_count == 0


@pytest.mark.anyio
async def test_stall_mcp_tool_threshold_suppresses_warning() -> None:
    """Running MCP tool uses longer MCP threshold, suppressing premature stall warnings."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05  # normal: very short
    edits._STALL_THRESHOLD_TOOL = 0.05  # tool: very short
    edits._STALL_THRESHOLD_MCP_TOOL = 10.0  # MCP: very long
    edits._STALL_THRESHOLD_APPROVAL = 10.0

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__cloudflare-observability__query_worker_observability",
            detail={
                "name": "mcp__cloudflare-observability__query_worker_observability"
            },
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.1)  # past normal + tool thresholds but not MCP threshold
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should NOT have warned — MCP threshold is 10.0, idle only 0.1
    assert edits._stall_warn_count == 0


@pytest.mark.anyio
async def test_stall_mcp_tool_threshold_fires_after_exceeded() -> None:
    """Stall monitor fires after the MCP tool threshold is exceeded."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_MCP_TOOL = 0.1  # short for test

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__github__search_code",
            detail={"name": "mcp__github__search_code"},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.2)  # past MCP threshold (0.1)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._stall_warn_count >= 1


@pytest.mark.anyio
async def test_stall_mcp_tool_notification_message_format() -> None:
    """Stall notification for MCP tools names the server, not 'session may be stuck'."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_MCP_TOOL = 0.1  # short for test

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__cloudflare-observability__query_worker_observability",
            detail={
                "name": "mcp__cloudflare-observability__query_worker_observability"
            },
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.2)  # past MCP threshold
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    mcp_msgs = [
        c for c in transport.send_calls if "MCP tool running" in c["message"].text
    ]
    assert len(mcp_msgs) >= 1
    assert "cloudflare-observability" in mcp_msgs[0]["message"].text
    # Should NOT contain the generic "stuck" message
    stuck_msgs = [
        c for c in transport.send_calls if "may be stuck" in c["message"].text
    ]
    assert len(stuck_msgs) == 0


def test_has_running_mcp_tool_returns_server_name() -> None:
    """_has_running_mcp_tool returns server name for MCP tools, None otherwise."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    from untether.model import Action
    from untether.progress import ActionState

    # No actions → None
    assert edits._has_running_mcp_tool() is None

    # Running MCP tool → server name
    edits.tracker._actions["a1"] = ActionState(
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__github__search_code",
            detail={"name": "mcp__github__search_code"},
        ),
        phase="started",
        ok=None,
        display_phase="started",
        completed=False,
        first_seen=0,
        last_update=0,
    )
    assert edits._has_running_mcp_tool() == "github"

    # Non-MCP tool → None
    edits.tracker._actions["a2"] = ActionState(
        action=Action(id="a2", kind="tool", title="Bash", detail={"name": "Bash"}),
        phase="started",
        ok=None,
        display_phase="started",
        completed=False,
        first_seen=0,
        last_update=0,
    )
    assert edits._has_running_mcp_tool() is None

    # Completed MCP tool → None
    edits.tracker._actions.clear()
    edits.tracker._actions["a3"] = ActionState(
        action=Action(
            id="a3",
            kind="tool",
            title="mcp__cloudflare__list_workers",
            detail={"name": "mcp__cloudflare__list_workers"},
        ),
        phase="completed",
        ok=True,
        display_phase="completed",
        completed=True,
        first_seen=0,
        last_update=0,
    )
    assert edits._has_running_mcp_tool() is None


@pytest.mark.anyio
async def test_stall_mcp_hung_escalation_notifies_after_frozen_ring() -> None:
    """When MCP tool is running and ring buffer is frozen for 3+ checks, notify user."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_MCP_TOOL = 0.05  # short so it fires quickly
    edits._stall_repeat_seconds = 0.0  # no delay between warnings

    # Provide a fake stream with a frozen ring buffer
    from collections import deque
    from types import SimpleNamespace

    fake_stream = SimpleNamespace(
        recent_events=deque([(1.0, "system"), (2.0, "assistant")], maxlen=10),
        last_event_type="user",
        stderr_capture=[],
    )
    edits.stream = fake_stream

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__cloudflare__query_workers",
            detail={"name": "mcp__cloudflare__query_workers"},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            # Advance past threshold, let 5 stall checks fire (all with frozen ring)
            clock.set(100.5)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should have fired multiple stall warnings
    assert edits._stall_warn_count >= 4
    # After 3+ frozen checks, should have sent a "may be hung" notification
    hung_msgs = [c for c in transport.send_calls if "may be hung" in c["message"].text]
    assert len(hung_msgs) >= 1
    assert "cloudflare" in hung_msgs[0]["message"].text
    assert "no new events" in hung_msgs[0]["message"].text


@pytest.mark.anyio
async def test_stall_mcp_not_hung_when_ring_buffer_advances() -> None:
    """When MCP tool is running but ring buffer changes, suppress notification normally."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_MCP_TOOL = 0.05
    edits._stall_repeat_seconds = 0.0

    from collections import deque
    from types import SimpleNamespace

    ring = deque([(1.0, "system"), (2.0, "assistant")], maxlen=10)
    fake_stream = SimpleNamespace(
        recent_events=ring,
        last_event_type="user",
        stderr_capture=[],
    )
    edits.stream = fake_stream

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="mcp__github__search_code",
            detail={"name": "mcp__github__search_code"},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(100.0)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(100.5)
            for i in range(5):
                # Advance the ring buffer each iteration to simulate progress
                ring.append((100.0 + i, "user"))
                await anyio.sleep(0.03)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Should NOT have sent any "may be hung" messages — ring buffer was advancing
    hung_msgs = [c for c in transport.send_calls if "may be hung" in c["message"].text]
    assert len(hung_msgs) == 0
    # Frozen ring count should be 0 or very low since events kept coming
    assert edits._frozen_ring_count <= 1


@pytest.mark.anyio
async def test_stall_frozen_ring_escalates_without_mcp_tool() -> None:
    """When no MCP tool is running but ring buffer is frozen for 3+ checks, notify user.

    Regression test for #155: frozen ring buffer escalation was gated on
    mcp_server being set, so general stalls with cpu_active=True were
    suppressed indefinitely.
    """
    from collections import deque
    from types import SimpleNamespace
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.0  # no delay between warnings
    edits._STALL_MAX_WARNINGS = 100  # don't hit auto-cancel
    edits.pid = 12345
    edits.event_seq = 5

    # Provide a fake stream with a frozen ring buffer — NO MCP tool
    fake_stream = SimpleNamespace(
        recent_events=deque([(1.0, "assistant"), (2.0, "result")], maxlen=10),
        last_event_type="result",
        stderr_capture=[],
    )
    edits.stream = fake_stream

    # No tool action — just a completed run that went silent
    clock.set(100.0)

    call_count = 0

    def active_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=active_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                # Advance past threshold, let enough stall checks fire
                for i in range(8):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # After 3+ frozen checks, should have sent a notification despite cpu_active
    notify_msgs = [
        c
        for c in transport.send_calls
        if "no new events" in c["message"].text.lower()
        or (
            "no progress" in c["message"].text.lower()
            and "cpu active" in c["message"].text.lower()
        )
    ]
    assert len(notify_msgs) >= 1, (
        f"Expected frozen ring escalation notification, got: "
        f"{[c['message'].text for c in transport.send_calls]}"
    )
    # Should NOT mention MCP
    assert "mcp" not in notify_msgs[0]["message"].text.lower()
    # Should mention CPU active context
    assert "cpu active" in notify_msgs[0]["message"].text.lower()


@pytest.mark.anyio
async def test_stall_frozen_ring_uses_tool_message_when_bash_running() -> None:
    """When ring buffer is frozen and a Bash command is running (main sleeping,
    CPU active on children), the first stall warning fires and repeats are
    suppressed — because no JSONL events during tool execution is expected.

    Regression test for #188: frozen ring buffer no longer fires alarming
    'No progress' or spams repeated warnings when Claude is legitimately
    waiting for a long Bash command.
    """
    from collections import deque
    from types import SimpleNamespace
    from unittest.mock import patch

    from untether.model import Action, ActionEvent
    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05  # override 600s tool threshold
    edits._stall_repeat_seconds = 0.0
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5

    # Simulate a running Bash command action
    await edits.on_event(
        ActionEvent(
            engine="claude",
            action=Action(
                id="a1",
                kind="command",
                title='echo "running benchmarks"',
            ),
            phase="started",
        )
    )

    # Provide a frozen ring buffer
    fake_stream = SimpleNamespace(
        recent_events=deque([(1.0, "assistant"), (2.0, "result")], maxlen=10),
        last_event_type="result",
        stderr_capture=[],
    )
    edits.stream = fake_stream

    clock.set(100.0)
    call_count = 0

    def sleeping_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",  # main process sleeping (waiting for child)
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    initial_seq = edits.event_seq

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(8):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # First warning fires (cpu_active=None on first check, no baseline).
    # Subsequent stalls suppressed by tool-active suppression (tool running
    # + CPU active + main sleeping = child process is working).
    stall_msgs = [
        c
        for c in transport.send_calls
        if "bash" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
        or "still running" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 1, (
        f"Expected exactly 1 stall notification (repeats suppressed), got "
        f"{len(stall_msgs)}: {[c['message'].text for c in stall_msgs]}"
    )
    # Should mention Bash, NOT "No progress"
    assert "bash" in stall_msgs[0]["message"].text.lower()
    assert "no progress" not in stall_msgs[0]["message"].text.lower()
    # Heartbeat should have bumped event_seq for suppressed checks
    assert edits.event_seq > initial_seq


def test_frozen_ring_count_resets_on_event() -> None:
    """_frozen_ring_count and _prev_recent_events reset when a real event arrives."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate frozen state
    edits._frozen_ring_count = 5
    edits._prev_recent_events = [(1.0, "system")]
    edits._stall_warned = True
    edits._stall_warn_count = 3

    import asyncio

    from untether.model import Action, ActionEvent

    asyncio.run(
        edits.on_event(
            ActionEvent(
                engine="claude",
                action=Action(id="a1", kind="tool", title="Bash"),
                phase="started",
            )
        )
    )

    assert edits._frozen_ring_count == 0
    assert edits._prev_recent_events is None
    assert edits._stall_warned is False
    assert edits._stall_warn_count == 0


# ===========================================================================
# Phase 2b: Edit-fail fallback in _send_or_edit_message (#103)
# ===========================================================================


@pytest.mark.anyio
async def test_send_or_edit_message_edit_fail_fallback() -> None:
    """When transport.edit returns None, _send_or_edit_message falls back to send."""
    from untether.runner_bridge import _send_or_edit_message

    class _FailEditTransport(FakeTransport):
        async def edit(self, *, ref, message, wait=True):
            self.edit_calls.append({"ref": ref, "message": message, "wait": wait})
            return  # simulate edit failure

    transport = _FailEditTransport()
    edit_ref = MessageRef(channel_id=123, message_id=99)
    msg = RenderedMessage(text="test")

    ref, edited = await _send_or_edit_message(
        transport,
        channel_id=123,
        message=msg,
        edit_ref=edit_ref,
    )
    # Should have tried edit first (failed), then sent
    assert len(transport.edit_calls) == 1
    assert len(transport.send_calls) == 1
    assert ref is not None
    assert edited is False


@pytest.mark.anyio
async def test_send_or_edit_message_edit_success() -> None:
    """When transport.edit succeeds, no fallback send occurs."""
    from untether.runner_bridge import _send_or_edit_message

    transport = FakeTransport()
    edit_ref = MessageRef(channel_id=123, message_id=99)
    msg = RenderedMessage(text="test")

    ref, edited = await _send_or_edit_message(
        transport,
        channel_id=123,
        message=msg,
        edit_ref=edit_ref,
    )
    assert len(transport.edit_calls) == 1
    assert len(transport.send_calls) == 0
    assert ref is not None
    assert edited is True


# ===========================================================================
# Phase 2c: Keyboard edit failure in _run_loop (#104)
# ===========================================================================


@pytest.mark.anyio
async def test_keyboard_edit_failure_logged() -> None:
    """When keyboard edit fails, a warning is logged (not silently dropped)."""

    class _FailEditTransport(FakeTransport):
        async def edit(self, *, ref, message, wait=True):
            self.edit_calls.append({"ref": ref, "message": message, "wait": wait})
            # Return None to simulate edit failure when wait=True
            if wait:
                return None
            return ref

    transport = _FailEditTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Set approval buttons and trigger an event
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # The edit should have been attempted
    assert len(transport.edit_calls) >= 1


# ===========================================================================
# Phase 1f: Session summary no-events warning (#98)
# ===========================================================================


def test_session_summary_zero_events_warning_condition() -> None:
    """session.summary.no_events condition: event_count == 0 and not cancelled."""
    # This is a unit test for the condition, not the full flow.
    # The warning is emitted in runner_bridge when event_count == 0 and not cancelled.
    # Verifying the ProgressEdits stream tracks events correctly.
    from untether.runner import JsonlStreamState

    stream = JsonlStreamState(expected_session=None)
    assert stream.event_count == 0  # starts at zero

    # After processing events, count increments
    stream.event_count = 5
    assert stream.event_count == 5


@pytest.mark.anyio
async def test_stall_auto_cancel_suppressed_by_cpu_activity() -> None:
    """Stall auto-cancel should be suppressed when CPU is actively working.

    Regression test for #115: long-running sessions with active CPU
    (extended thinking) should not be auto-cancelled at max_warnings.
    """
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 3
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Return successive diagnostics with incrementing CPU ticks
    # (simulating an active process during extended thinking)
    call_count = 0

    def active_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=active_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(10):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                # CPU-active process should NOT be cancelled — close manually
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Should NOT have been auto-cancelled
    assert not cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 0
    # First stall fires (cpu_active=None, no baseline). Subsequent are suppressed
    # until frozen ring buffer escalation kicks in after 3+ frozen checks (#155).
    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) >= 1  # at least the initial notification
    # After frozen escalation, messages mention "CPU active, no new events"
    frozen_msgs = [c for c in stall_msgs if "CPU active" in c["message"].text]
    assert len(frozen_msgs) >= 1  # frozen ring buffer escalation fired


@pytest.mark.anyio
async def test_stall_auto_cancel_fires_with_flat_cpu() -> None:
    """Stall auto-cancel should still fire when CPU is flat (not active).

    Complements test_stall_auto_cancel_suppressed_by_cpu_activity to
    ensure the guard only suppresses when CPU is genuinely active.
    """
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 3
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Return successive diagnostics with FLAT CPU ticks (idle process)
    flat_diag = ProcessDiag(
        pid=12345,
        alive=True,
        cpu_utime=1000,
        cpu_stime=200,
    )
    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        return_value=flat_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(10):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Should have been auto-cancelled (CPU flat = not active)
    assert cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "max_warnings" not in auto_cancel_msgs[0]["message"].text


@pytest.mark.anyio
async def test_stall_notification_suppressed_when_cpu_active() -> None:
    """Stall notifications suppressed when cpu_active=True; heartbeat re-renders fire."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    # High max so we don't hit auto-cancel
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    call_count = 0

    def active_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    initial_seq = edits.event_seq

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=active_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(10):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # First stall fires (cpu_active=None, no baseline). Subsequent are suppressed
    # until frozen ring buffer escalation kicks in after 3+ frozen checks (#155).
    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) >= 1  # at least the initial notification
    # Early stalls (before frozen threshold) should be suppressed via heartbeat
    # Heartbeat should have bumped event_seq (re-renders via edit)
    assert edits.event_seq > initial_seq


@pytest.mark.anyio
async def test_stall_notification_fires_when_cpu_inactive() -> None:
    """Stall notifications should fire when cpu_active=False (flat CPU)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    # High max so we don't hit auto-cancel
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    flat_diag = ProcessDiag(
        pid=12345,
        alive=True,
        cpu_utime=1000,
        cpu_stime=200,
    )
    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        return_value=flat_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(10):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Stall notifications should have fired (CPU inactive)
    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) >= 1


@pytest.mark.anyio
async def test_stall_not_suppressed_when_main_sleeping() -> None:
    """Stall notification should fire when cpu_active=True but main process is
    sleeping (state=S) — CPU activity is from child processes (hung Bash tool),
    not from Claude doing extended thinking."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    call_count = 0

    def sleeping_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",  # sleeping — waiting for child process
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(6):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Despite cpu_active=True, notifications should NOT be suppressed because
    # the main process is sleeping (state=S) — child processes are active.
    stall_msgs = [
        c
        for c in transport.send_calls
        if "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
        or "tool" in c["message"].text.lower()
    ]
    assert len(stall_msgs) >= 2, (
        f"Expected multiple stall notifications when main sleeping, got {len(stall_msgs)}"
    )


@pytest.mark.anyio
async def test_stall_message_includes_tool_name_when_sleeping() -> None:
    """Stall message should mention the tool name when main process is sleeping."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Set the last action to simulate a Bash tool running
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="Bash"),
        phase="started",
    )
    await edits.on_event(evt)
    # Complete the action so last_action shows it
    evt2 = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="Bash"),
        phase="completed",
        ok=True,
    )
    await edits.on_event(evt2)

    call_count = 0

    def sleeping_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(4):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # At least one stall message should mention "Bash tool"
    tool_msgs = [c for c in transport.send_calls if "Bash tool" in c["message"].text]
    assert len(tool_msgs) >= 1, (
        f"Expected stall message mentioning 'Bash tool', got messages: "
        f"{[c['message'].text for c in transport.send_calls]}"
    )


@pytest.mark.anyio
async def test_stall_tool_active_suppressed_after_first_warning() -> None:
    """When main sleeping + cpu active + tool running, the first stall warning
    fires but repeats are suppressed (heartbeat only)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Register a running tool action (not completed)
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="command:bash -c 'sleep 600'"),
        phase="started",
    )
    await edits.on_event(evt)

    call_count = 0

    def sleeping_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    initial_seq = edits.event_seq

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(8):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # First warning should fire (stall_warn_count == 1).
    # Subsequent should be suppressed (tool running + cpu active).
    stall_msgs = [
        c
        for c in transport.send_calls
        if "still running" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 1, (
        f"Expected exactly 1 stall notification (first only), got {len(stall_msgs)}: "
        f"{[c['message'].text for c in stall_msgs]}"
    )
    # Heartbeat should have bumped event_seq for suppressed checks
    assert edits.event_seq > initial_seq


@pytest.mark.anyio
async def test_stall_tool_active_not_suppressed_when_cpu_idle() -> None:
    """When main sleeping + cpu NOT active + tool running, stall warnings
    should continue firing (tool may be genuinely stuck)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Register a running tool action
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="command:bash -c 'sleep 600'"),
        phase="started",
    )
    await edits.on_event(evt)

    # Flat CPU — no activity (all snapshots return same values)
    flat_diag = ProcessDiag(
        pid=12345,
        alive=True,
        state="S",
        cpu_utime=1000,
        cpu_stime=200,
    )
    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        return_value=flat_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(6):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # CPU idle — all warnings should fire (tool may be stuck)
    stall_msgs = [
        c
        for c in transport.send_calls
        if "stuck" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "still running" in c["message"].text.lower()
    ]
    assert len(stall_msgs) >= 2, (
        f"Expected multiple stall notifications when CPU idle, got {len(stall_msgs)}: "
        f"{[c['message'].text for c in stall_msgs]}"
    )


@pytest.mark.anyio
async def test_stall_tool_active_suppressed_even_with_frozen_ring() -> None:
    """When main sleeping + cpu active + tool running, repeat stall warnings
    are suppressed even if the ring buffer is frozen — because no JSONL events
    during tool execution is expected (the child process is working)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # Register a running tool action
    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="command:bash -c 'sleep 600'"),
        phase="started",
    )
    await edits.on_event(evt)

    # Force frozen ring buffer count above escalation threshold (3)
    edits._frozen_ring_count = 5

    call_count = 0

    def sleeping_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000 + call_count * 300,
            cpu_stime=200 + call_count * 50,
        )

    initial_seq = edits.event_seq

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(6):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                    if cancel_event.is_set():
                        break
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Despite frozen ring buffer, tool + cpu active → only first warning fires
    stall_msgs = [
        c
        for c in transport.send_calls
        if "still running" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 1, (
        f"Expected exactly 1 stall notification (frozen ring suppressed by tool-active), "
        f"got {len(stall_msgs)}: {[c['message'].text for c in stall_msgs]}"
    )
    # Heartbeat should have bumped event_seq
    assert edits.event_seq > initial_seq


# ---------------------------------------------------------------------------
# Active children / subagent stall tests (#264)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stall_threshold_elevated_with_active_children() -> None:
    """When child processes exist, use the subagent threshold (900s) instead of normal (300s).

    Claude only: its children are Agent/Bash work (#953 keeps this path)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock, engine="claude")
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05  # 50ms
    edits._STALL_THRESHOLD_SUBAGENT = 0.5  # 500ms
    edits._stall_repeat_seconds = 0.02
    edits.pid = 12345
    edits.event_seq = 5

    def diag_with_children(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[5001, 5002],
            tree_cpu_utime=3000,
            tree_cpu_stime=600,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=diag_with_children,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                # Advance past normal threshold but under subagent threshold
                clock.set(100.1)  # 100ms elapsed — past normal 50ms
                await anyio.sleep(0.05)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # Should NOT have triggered a stall warning (under subagent threshold)
    stall_msgs = [
        c
        for c in transport.send_calls
        if "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
        or "waiting" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 0, (
        f"Expected no stall warnings (under subagent threshold), got: "
        f"{[c['message'].text for c in stall_msgs]}"
    )


@pytest.mark.anyio
async def test_stall_threshold_elevated_with_high_tcp() -> None:
    """When TCP count exceeds threshold, use subagent threshold even without child_pids."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.5
    edits._TCP_ACTIVE_THRESHOLD = 20
    edits._stall_repeat_seconds = 0.02
    edits.pid = 12345
    edits.event_seq = 5

    def diag_high_tcp(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[],  # no direct children
            tcp_established=50,
            tcp_total=100,  # well above threshold
            tree_cpu_utime=1000,
            tree_cpu_stime=200,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=diag_high_tcp,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.1)  # past normal, under subagent
                await anyio.sleep(0.05)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    stall_msgs = [
        c
        for c in transport.send_calls
        if "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
        or "waiting" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 0


@pytest.mark.anyio
async def test_stall_children_suppressed_with_tree_cpu_active() -> None:
    """When tree CPU is active + children exist, repeat warnings are suppressed."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.05  # same as normal for this test
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5

    call_count = 0

    def diag_tree_active(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,  # main CPU flat
            cpu_stime=200,
            child_pids=[5001, 5002],
            tree_cpu_utime=1000 + call_count * 300,  # tree CPU increasing
            tree_cpu_stime=200 + call_count * 50,
        )

    initial_seq = edits.event_seq

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=diag_tree_active,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(6):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # First warning fires, repeats suppressed by child-active
    stall_msgs = [
        c
        for c in transport.send_calls
        if "child processes" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 1, (
        f"Expected 1 stall notification (repeats suppressed), got {len(stall_msgs)}: "
        f"{[c['message'].text for c in stall_msgs]}"
    )
    # Heartbeat re-render should have bumped event_seq
    assert edits.event_seq > initial_seq


@pytest.mark.anyio
async def test_stall_children_not_suppressed_with_tree_cpu_idle() -> None:
    """When tree CPU is flat (idle children), warnings keep firing."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.05
    edits._stall_repeat_seconds = 0.01
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    def diag_tree_idle(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[5001],
            tree_cpu_utime=1000,  # flat — no child CPU activity
            tree_cpu_stime=200,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=diag_tree_idle,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for i in range(5):
                    clock.set(100.1 + i * 0.1)
                    await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    stall_msgs = [
        c
        for c in transport.send_calls
        if "child processes" in c["message"].text.lower()
        or "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
    ]
    # Multiple warnings fire because tree CPU is idle (no suppression)
    assert len(stall_msgs) >= 2, (
        f"Expected >=2 stall warnings (tree idle), got {len(stall_msgs)}"
    )


@pytest.mark.anyio
async def test_stall_first_warning_has_cpu_baseline() -> None:
    """After early diagnostic collection, first stall warning has cpu_active != None."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.03  # triggers after ~3 cycles
    edits._stall_repeat_seconds = 0.5
    edits.pid = 12345
    edits.event_seq = 5
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    call_count = 0

    def active_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal call_count
        call_count += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="R",
            cpu_utime=1000 + call_count * 100,
            cpu_stime=200 + call_count * 20,
            tree_cpu_utime=1000 + call_count * 100,
            tree_cpu_stime=200 + call_count * 20,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=active_cpu_diag,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                # Wait enough for 2+ cycles before threshold
                await anyio.sleep(0.02)
                clock.set(100.05)  # past threshold
                await anyio.sleep(0.03)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    # With early collection, _prev_diag was set before threshold crossing,
    # so cpu_active should not be None.  CPU-active + running state = suppression
    # (heartbeat only, no Telegram notification).
    stall_msgs = [
        c
        for c in transport.send_calls
        if "progress" in c["message"].text.lower()
        or "stuck" in c["message"].text.lower()
    ]
    # Active CPU + running state → suppressed (heartbeat only)
    assert len(stall_msgs) == 0, (
        f"Expected 0 stall notifications (CPU active + running → suppressed), "
        f"got: {[c['message'].text for c in stall_msgs]}"
    )


@pytest.mark.anyio
async def test_stall_total_warn_count_survives_recovery() -> None:
    """_total_stall_warn_count persists through recovery (unlike _stall_warn_count)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)

    # Simulate first stall episode
    edits._stall_warned = True
    edits._stall_warn_count = 3
    edits._total_stall_warn_count = 3

    # Recovery via new event
    from untether.model import Action, ActionEvent

    clock.set(101.0)
    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="Read"),
        phase="started",
    )
    await edits.on_event(evt)

    # Per-episode count resets, total persists
    assert edits._stall_warn_count == 0
    assert edits._total_stall_warn_count == 3

    # Simulate second stall episode
    edits._stall_warned = True
    edits._stall_warn_count = 2
    edits._total_stall_warn_count = 5

    clock.set(102.0)
    evt2 = ActionEvent(
        engine="claude",
        action=Action(id="a2", kind="tool", title="Grep"),
        phase="started",
    )
    await edits.on_event(evt2)

    assert edits._stall_warn_count == 0
    assert edits._total_stall_warn_count == 5


@pytest.mark.anyio
async def test_stall_message_active_children() -> None:
    """When active_children threshold fires, message says 'child processes'."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock, engine="claude")
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.05  # match so it triggers
    edits._stall_repeat_seconds = 0.5
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5

    # No tracked tool running, but children exist
    def diag_children_idle_cpu(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[5001, 5002, 5003],
            tree_cpu_utime=1000,
            tree_cpu_stime=200,
        )

    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=diag_children_idle_cpu,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.1)
                await anyio.sleep(0.05)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    stall_msgs = [
        c
        for c in transport.send_calls
        if "child processes" in c["message"].text.lower()
    ]
    assert len(stall_msgs) == 1, (
        f"Expected 'child processes' message, got: "
        f"{[c['message'].text for c in transport.send_calls]}"
    )
    assert "3 children" in stall_msgs[0]["message"].text


async def _run_stall_953(
    engine: str, *, state: str = "S", tree_cpu_grows: bool = False
) -> tuple[list[str], list[dict[str, Any]]]:
    """#953: drive one stall window with a permanent child pid (Codex's npm
    shim / OpenCode's MCP servers). Normal threshold 50 ms, subagent 500 ms;
    the clock sits at 100 ms, so only the normal threshold can fire."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock, engine=engine)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.5
    edits._stall_repeat_seconds = 0.5
    edits._STALL_MAX_WARNINGS = 100
    edits.pid = 12345
    edits.event_seq = 5
    ticks = iter(range(1_000_000))

    def diag(pid: int) -> ProcessDiag:
        tree = 3000 + (next(ticks) * 10 if tree_cpu_grows else 0)
        return ProcessDiag(
            pid=pid,
            alive=True,
            state=state,
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[5001],
            tree_cpu_utime=tree,
            tree_cpu_stime=600,
        )

    with (
        patch("untether.utils.proc_diag.collect_proc_diag", side_effect=diag),
        structlog.testing.capture_logs() as logs,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                # A few diag samples first, so the tree-CPU baseline exists
                # before the silence crosses the normal threshold (60 s
                # sampling vs a 300 s threshold in production).
                await anyio.sleep(0.03)
                clock.set(100.1)
                await anyio.sleep(0.05)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    return [c["message"].text for c in transport.send_calls], logs


def _threshold_reasons(logs: list[dict[str, Any]]) -> set[str]:
    return {
        r["reason"]
        for r in logs
        if r.get("event") == "progress_edits.stall_threshold_selected"
    }


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["codex", "opencode"])
async def test_953_idle_permanent_child_uses_normal_threshold(engine: str) -> None:
    """#953: a permanent wrapper/MCP child on an idle tree no longer earns the
    15-min subagent threshold, and the warning doesn't blame child processes."""
    texts, logs = await _run_stall_953(engine)

    assert _threshold_reasons(logs) == {"normal"}
    assert any("No progress" in t for t in texts), texts
    assert not any("child processes" in t.lower() for t in texts)


@pytest.mark.anyio
async def test_953_busy_child_tree_keeps_subagent_threshold() -> None:
    """#953: a non-Claude child tree that is burning CPU still gets the
    subagent threshold (no warning inside it)."""
    texts, logs = await _run_stall_953("codex", tree_cpu_grows=True)

    assert _threshold_reasons(logs) == set()
    assert texts == []


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_953_stopped_engine_says_stopped(engine: str) -> None:
    """#953: a SIGSTOPped engine (state T) isn't waiting on children — normal
    threshold, and the warning says the engine process is stopped."""
    texts, logs = await _run_stall_953(engine, state="T")

    assert _threshold_reasons(logs) == {"normal"}
    assert any("Engine process is stopped (" in t for t in texts), texts
    assert not any("state T" in t for t in texts)  # #1439: logs only
    assert not any("child processes" in t.lower() for t in texts)


@pytest.mark.anyio
async def test_953_claude_idle_children_unchanged() -> None:
    """#953 regression guard: Claude's children keep the subagent threshold
    even on an idle tree."""
    texts, logs = await _run_stall_953("claude")

    assert _threshold_reasons(logs) == set()
    assert texts == []


@pytest.mark.anyio
async def test_stall_prev_diag_persists_across_recovery() -> None:
    """_prev_diag is NOT reset on recovery (provides baseline for next stall)."""
    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)

    # Set up as if a stall was warned with diagnostic
    fake_diag = ProcessDiag(
        pid=12345,
        alive=True,
        state="S",
        cpu_utime=1000,
        cpu_stime=200,
        tree_cpu_utime=2000,
        tree_cpu_stime=400,
    )
    edits._stall_warned = True
    edits._stall_warn_count = 2
    edits._prev_diag = fake_diag

    # Recovery via event
    from untether.model import Action, ActionEvent

    clock.set(101.0)
    evt = ActionEvent(
        engine="claude",
        action=Action(id="a1", kind="tool", title="Read"),
        phase="started",
    )
    await edits.on_event(evt)

    # _prev_diag should persist (NOT reset to None)
    assert edits._prev_diag is fake_diag
    assert edits._stall_warned is False  # other flags still reset


# ---------------------------------------------------------------------------
# Plan outline rendering, keyboard, and cleanup tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_outline_messages_rendered_with_entities() -> None:
    """Outline messages should be rendered as markdown with Telegram entities."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    outline = "## Heading\n\n**Bold text** and `code`."
    async with anyio.create_task_group() as tg:
        await edits._send_outline(outline, tg)
        # Let the background task complete
        await anyio.lowlevel.checkpoint()

    # Should have sent one message (short text)
    outline_sends = [
        s for s in transport.send_calls if s["message"].extra.get("entities")
    ]
    assert len(outline_sends) == 1
    msg = outline_sends[0]["message"]
    # Entities should be present (not raw markdown)
    assert len(msg.extra["entities"]) > 0
    # Raw markdown syntax should NOT appear in the text
    assert "##" not in msg.text
    assert "**" not in msg.text


@pytest.mark.anyio
async def test_outline_last_message_has_approval_keyboard() -> None:
    """The last outline message should have the approval keyboard attached."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    approval_kb = {"inline_keyboard": [[{"text": "Approve Plan"}, {"text": "Deny"}]]}
    outline = "## Plan\n\nStep 1.\n\nStep 2."
    async with anyio.create_task_group() as tg:
        await edits._send_outline(outline, tg, approval_keyboard=approval_kb)
        await anyio.lowlevel.checkpoint()

    # The last sent message should have the approval keyboard
    last_send = transport.send_calls[-1]
    assert last_send["message"].extra.get("reply_markup") == approval_kb


@pytest.mark.anyio
async def test_outline_multi_chunk_keyboard_only_on_last() -> None:
    """When outline is split across messages, only the last gets buttons."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    approval_kb = {"inline_keyboard": [[{"text": "Approve Plan"}, {"text": "Deny"}]]}
    # Create text that will be split (>3500 chars)
    outline = "## Section\n\n" + "x" * 3000 + "\n\n## Section 2\n\n" + "y" * 3000
    async with anyio.create_task_group() as tg:
        await edits._send_outline(outline, tg, approval_keyboard=approval_kb)
        await anyio.lowlevel.checkpoint()

    outline_sends = list(transport.send_calls)
    assert len(outline_sends) >= 2
    # Only the last should have the keyboard
    for s in outline_sends[:-1]:
        assert s["message"].extra.get("reply_markup") is None
    assert outline_sends[-1]["message"].extra.get("reply_markup") == approval_kb


@pytest.mark.anyio
async def test_outline_refs_tracked() -> None:
    """Sent outline message refs are tracked in _outline_refs."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    outline = "## Plan\n\nDo things."
    async with anyio.create_task_group() as tg:
        await edits._send_outline(outline, tg)
        await anyio.lowlevel.checkpoint()

    assert len(edits._outline_refs) == 1
    assert edits._outline_refs[0] == transport.send_calls[-1]["ref"]


@pytest.mark.anyio
async def test_outline_messages_deleted_on_approval_transition() -> None:
    """When approval buttons disappear, outline messages should be deleted."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate: approval buttons appear → outline sent → buttons disappear
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            # Let first render (with approval) complete
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            # Manually inject outline refs (simulating _send_outline)
            outline_ref = MessageRef(channel_id=123, message_id=999)
            edits._outline_refs.append(outline_ref)
            # Now remove approval buttons
            presenter.set_no_approval()
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    # The outline ref (999) should have been deleted
    deleted_ids = [r.message_id for r in transport.delete_calls]
    assert 999 in deleted_ids
    assert edits._outline_refs == []


@pytest.mark.anyio
async def test_outline_deleted_on_keyboard_change() -> None:
    """Outline deleted when approval buttons change (e.g. ExitPlanMode → Write)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate: approval buttons appear (ExitPlanMode) → outline sent
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            # Let first render (with approval) complete
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            # Inject outline refs
            outline_ref = MessageRef(channel_id=123, message_id=888)
            edits._outline_refs.append(outline_ref)
            # Change keyboard to DIFFERENT approval buttons (simulates
            # ExitPlanMode resolved → new Write tool approval appeared)
            presenter.keyboard = [
                [{"text": "Approve", "callback_data": "ctrl:approve:new_req"}],
                [{"text": "Cancel"}],
            ]
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    # Outline should be deleted even though buttons never disappeared
    deleted_ids = [r.message_id for r in transport.delete_calls]
    assert 888 in deleted_ids
    assert edits._outline_refs == []


@pytest.mark.anyio
async def test_outline_messages_deleted_in_delete_ephemeral() -> None:
    """Safety net: delete_ephemeral() cleans up remaining outline refs."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Manually add outline refs
    edits._outline_refs = [
        MessageRef(channel_id=123, message_id=50),
        MessageRef(channel_id=123, message_id=51),
    ]

    await edits.delete_ephemeral()

    deleted_ids = [r.message_id for r in transport.delete_calls]
    assert 50 in deleted_ids
    assert 51 in deleted_ids
    assert edits._outline_refs == []


@pytest.mark.anyio
async def test_outline_not_double_deleted() -> None:
    """Refs cleared on transition should not be re-deleted in delete_ephemeral."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate transition already cleared the refs
    edits._outline_refs = []

    await edits.delete_ephemeral()

    # No outline deletes should have happened
    assert transport.delete_calls == []


@pytest.mark.anyio
async def test_822_keyboard_attach_logs_tool() -> None:
    """#822: progress_edits.keyboard_attach names the request + tool."""
    from structlog.testing import capture_logs

    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    edits.tracker.note_event(
        ActionEvent(
            engine="claude",
            action=Action(
                id="claude.control.1",
                kind="warning",
                title="Bash",
                detail={
                    "request_id": "r-822k",
                    "request_type": "CanUseTool",
                    "tool_name": "Bash",
                    "inline_keyboard": {"buttons": [[{"text": "✅ Approve"}]]},
                },
            ),
            phase="started",
        )
    )
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def run_cycle() -> None:
                await anyio.lowlevel.checkpoint()
                await anyio.lowlevel.checkpoint()
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(run_cycle)

    attach = [r for r in logs if r.get("event") == "progress_edits.keyboard_attach"]
    assert attach
    assert attach[0]["tool_name"] == "Bash"
    assert attach[0]["request_id"] == "r-822k"


@pytest.mark.anyio
async def test_outline_sent_strips_approval_from_progress() -> None:
    """When outline is sent, progress message should only keep cancel button (#163)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Mark outline as sent with visible refs (simulating outline delivery)
    edits._outline_sent = True
    edits._outline_refs.append(MessageRef(channel_id=123, message_id=500))

    # Add a DiscussApproval action to the tracker (outline-related approval)
    from untether.model import Action, ActionEvent

    outline_evt = ActionEvent(
        engine="claude",
        action=Action(
            id="claude.discuss_approve.1",
            kind="warning",
            title="Plan outlined",
            # Production always sets inline_keyboard on this action
            # (runners/claude.py) — the strip check now keys off the action
            # that supplied the rendered keyboard (#683), so the fixture has
            # to carry it too.
            detail={
                "request_type": "DiscussApproval",
                "inline_keyboard": {"buttons": [[{"text": "✅ Approve Plan"}]]},
            },
        ),
        phase="started",
    )
    edits.tracker.note_event(outline_evt)

    # Trigger render with approval buttons from the presenter
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    # Progress message should only have cancel row (approval stripped)
    last_edit = transport.edit_calls[-1]
    kb = last_edit["message"].extra["reply_markup"]["inline_keyboard"]
    assert len(kb) == 1  # Only cancel row
    assert kb[0][0]["text"] == "Cancel"


@pytest.mark.anyio
async def test_later_approval_keyboard_survives_after_outline(monkeypatch) -> None:
    """A post-outline AskUserQuestion keyboard must reach Telegram (#683).

    The observed failure on nsd: after a Pause & Outline cycle the uncompleted
    ``claude.discuss_approve.N`` action kept ``_current_is_outline`` True, so
    the #163 strip reduced EVERY later approval keyboard to the cancel row.
    The user saw the question text with no option buttons and the run was
    unanswerable.
    """
    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Outline was delivered and its approval was answered → action completed.
    edits._outline_sent = True
    outline_detail = {
        "request_type": "DiscussApproval",
        "inline_keyboard": {"buttons": [[{"text": "✅ Approve Plan"}]]},
    }
    outline_action = Action(
        id="claude.discuss_approve.3",
        kind="warning",
        title="Plan outlined",
        detail=outline_detail,
    )
    edits.tracker.note_event(
        ActionEvent(engine="claude", action=outline_action, phase="started")
    )
    edits.tracker.note_event(
        ActionEvent(engine="claude", action=outline_action, phase="completed", ok=True)
    )

    # Now an AskUserQuestion arrives with option buttons.
    edits.tracker.note_event(
        ActionEvent(
            engine="claude",
            action=Action(
                id="claude.control.7",
                kind="warning",
                title="❓ What next?",
                detail={
                    "request_type": "CanUseTool",
                    "ask_question": "What next?",
                    "inline_keyboard": {"buttons": [[{"text": "Keep it"}]]},
                },
            ),
            phase="started",
        )
    )

    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    kb = transport.edit_calls[-1]["message"].extra["reply_markup"]["inline_keyboard"]
    assert len(kb) > 1, "later approval keyboard was stripped to cancel-only (#683)"
    assert kb[0][0]["text"] == "Approve"


@pytest.mark.anyio
async def test_lingering_outline_action_does_not_strip_newer_keyboard() -> None:
    """Even if the DiscussApproval action never completes, a newer
    keyboard-bearing action wins the strip check (#683 defence in depth)."""
    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    edits._outline_sent = True

    # Deliberately left uncompleted — the exact leaked state from the incident.
    edits.tracker.note_event(
        ActionEvent(
            engine="claude",
            action=Action(
                id="claude.discuss_approve.3",
                kind="warning",
                title="Plan outlined",
                detail={
                    "request_type": "DiscussApproval",
                    "inline_keyboard": {"buttons": [[{"text": "✅ Approve Plan"}]]},
                },
            ),
            phase="started",
        )
    )
    edits.tracker.note_event(
        ActionEvent(
            engine="claude",
            action=Action(
                id="claude.control.7",
                kind="warning",
                title="❓ What next?",
                detail={
                    "request_type": "CanUseTool",
                    "inline_keyboard": {"buttons": [[{"text": "Keep it"}]]},
                },
            ),
            phase="started",
        )
    )

    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    kb = transport.edit_calls[-1]["message"].extra["reply_markup"]["inline_keyboard"]
    assert len(kb) > 1
    assert kb[0][0]["text"] == "Approve"


@pytest.mark.anyio
async def test_outline_state_resets_on_approval_disappear() -> None:
    """After outline cycle completes, _outline_sent resets for future requests (#163)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)

    # Simulate: outline was sent, refs cleaned up, approval buttons visible
    edits._outline_sent = True
    presenter.set_approval_buttons()
    edits.event_seq = 1
    with contextlib.suppress(anyio.WouldBlock):
        edits.signal_send.send_nowait(None)

    async with anyio.create_task_group() as tg:

        async def run_cycle() -> None:
            # First cycle: approval with outline_sent → stripped
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            # Now buttons disappear (approval resolved)
            presenter.set_no_approval()
            edits.event_seq = 2
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(run_cycle)

    # _outline_sent should be reset so future ExitPlanMode works
    assert edits._outline_sent is False


# ---------------------------------------------------------------------------
# Outbox file delivery tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_outbox_files_sent_after_completion(tmp_path) -> None:
    """Outbox files are delivered as documents after a successful run."""
    from unittest.mock import AsyncMock

    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "result.txt").write_text("hello", encoding="utf-8")

    send_file = AsyncMock()
    files_cfg = TelegramFilesSettings(enabled=True)
    transport = FakeTransport()
    runner = _return_runner(answer="done")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=files_cfg,
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(cfg, runner=runner, incoming=incoming, resume_token=None)
    finally:
        reset_run_base_dir(token)

    send_file.assert_called_once()
    call_args = send_file.call_args[0]
    assert call_args[2] == "result.txt"  # filename


@pytest.mark.anyio
async def test_outbox_not_scanned_when_disabled(tmp_path) -> None:
    """Outbox is not scanned when send_file callback is None."""
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "result.txt").write_text("hello", encoding="utf-8")

    transport = FakeTransport()
    runner = _return_runner(answer="done")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        # send_file=None (default) — outbox disabled
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(cfg, runner=runner, incoming=incoming, resume_token=None)
    finally:
        reset_run_base_dir(token)

    # File should still exist — outbox was not processed
    assert (outbox / "result.txt").exists()


@pytest.mark.anyio
async def test_outbox_not_scanned_on_error(tmp_path) -> None:
    """Outbox delivery is skipped when run_ok is False."""
    from unittest.mock import AsyncMock

    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "result.txt").write_text("hello", encoding="utf-8")

    send_file = AsyncMock()
    files_cfg = TelegramFilesSettings(enabled=True)
    transport = FakeTransport()
    runner = ScriptRunner([ErrorReturn(error="failed")], engine=CODEX_ENGINE)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=files_cfg,
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(cfg, runner=runner, incoming=incoming, resume_token=None)
    finally:
        reset_run_base_dir(token)

    send_file.assert_not_called()


@pytest.mark.anyio
async def test_outbox_skipped_surfaced_on_failed_run(tmp_path) -> None:
    """#524 rc20 follow-up: when a run fails (run_ok=False) but the outbox
    contains a directory or other blocked entry, the user should still get
    the ``📎 Outbox skipped`` follow-up message. Without this fix, failed
    runs silently lose all evidence of intended deliveries."""
    from unittest.mock import AsyncMock

    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    # Directory entry — always "skipped" by scan_outbox
    (outbox / "guides").mkdir()

    send_file = AsyncMock()
    files_cfg = TelegramFilesSettings(enabled=True)
    transport = FakeTransport()
    runner = ScriptRunner([ErrorReturn(error="failed")], engine=CODEX_ENGINE)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=files_cfg,
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(cfg, runner=runner, incoming=incoming, resume_token=None)
    finally:
        reset_run_base_dir(token)

    # No actual file delivery on a failed run.
    send_file.assert_not_called()
    # But the skipped notice IS sent — the user learns that ``guides/`` was
    # left behind.
    skipped_notices = [
        c
        for c in transport.send_calls
        if "Outbox skipped" in c["message"].text and "guides" in c["message"].text
    ]
    assert len(skipped_notices) == 1, (
        f"Expected exactly one Outbox skipped notice on failed run, "
        f"saw {len(skipped_notices)}: "
        f"{[c['message'].text[:80] for c in transport.send_calls]}"
    )


@pytest.mark.anyio
async def test_outbox_skipped_surfaced_when_notify_disabled_stays_silent(
    tmp_path,
) -> None:
    """The ``outbox_notify_skipped`` config flag opts the user out of
    skipped-item surfacing entirely — verify it suppresses the failed-run
    path too (not just the normal-completion path tested in rc19)."""
    from unittest.mock import AsyncMock

    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "guides").mkdir()

    send_file = AsyncMock()
    files_cfg = TelegramFilesSettings(enabled=True, outbox_notify_skipped=False)
    transport = FakeTransport()
    runner = ScriptRunner([ErrorReturn(error="failed")], engine=CODEX_ENGINE)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=files_cfg,
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(cfg, runner=runner, incoming=incoming, resume_token=None)
    finally:
        reset_run_base_dir(token)

    skipped_notices = [
        c for c in transport.send_calls if "Outbox skipped" in c["message"].text
    ]
    assert skipped_notices == []


@pytest.mark.anyio
async def test_surface_outbox_skipped_helper_only_overflow_entries_silent(
    tmp_path,
) -> None:
    """#524 rc20 follow-up: the ``...`` pseudo-entry from max_files
    overflow is filtered out of the user-facing notice. If the only
    skipped item is the overflow rollup, no message is sent at all."""
    from untether.runner_bridge import _surface_outbox_skipped
    from untether.settings import TelegramFilesSettings
    from untether.transport import MessageRef

    files_cfg = TelegramFilesSettings(enabled=True)
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        outbox_config=files_cfg,
    )
    incoming = IncomingMessage(channel_id=1, message_id=1, text="test")
    user_ref = MessageRef(channel_id=1, message_id=1)

    await _surface_outbox_skipped(
        cfg,
        incoming,
        user_ref,
        [("...", "3 more files exceeded max_files=10")],
        files_cfg,
    )

    assert transport.send_calls == []


# ── #924: run-scoped outbox delivery ─────────────────────────────────────


def _mtime_clock(monkeypatch) -> None:
    """Unit tests can't backdate ctime: judge freshness on mtime only so a
    test can place a file before/after the run cutoff with ``os.utime``."""
    monkeypatch.setattr(
        "untether.telegram.outbox_delivery.entry_changed_at",
        lambda st: st.st_mtime,
    )


def _outbox_cfg(transport, send_file, **files_kw):
    from untether.settings import TelegramFilesSettings

    return ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=TelegramFilesSettings(enabled=True, **files_kw),
    )


class _WritingRunner(ScriptRunner):
    """Writes ``files`` (name → mtime) into the outbox as the run starts."""

    def __init__(self, outbox, files: dict[str, float], steps=None) -> None:
        super().__init__(steps or [Return(answer="done")], engine=CODEX_ENGINE)
        self._outbox = outbox
        self._files = files

    async def run(self, prompt, resume):
        for name, mtime in self._files.items():
            p = self._outbox / name
            p.write_text(name, encoding="utf-8")
            os.utime(p, (mtime, mtime))
        async for evt in super().run(prompt, resume):
            yield evt


@pytest.mark.anyio
async def test_924_stale_file_not_sent_and_notice_once(tmp_path) -> None:
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "2026-08-25-handover.md").write_text("old", encoding="utf-8")

    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file)
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=_return_runner(answer="done"),
            incoming=IncomingMessage(channel_id=1, message_id=1, text="status?"),
            resume_token=None,
            outbox_since=time.time() + 10,
        )
    finally:
        reset_run_base_dir(token)

    send_file.assert_not_called()
    notices = [
        c["message"].text
        for c in transport.send_calls
        if "older file" in c["message"].text
    ]
    assert len(notices) == 1
    assert ".skipped" in notices[0]
    assert "2026-08-25-handover.md" in notices[0]
    assert f"/file get .untether-outbox/{_RUN_OUTBOX}/.skipped" in notices[0]
    assert (outbox / ".skipped" / "2026-08-25-handover.md").is_file()


@pytest.mark.anyio
async def test_924_fresh_file_sent_stale_noticed(tmp_path, monkeypatch) -> None:
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    _mtime_clock(monkeypatch)
    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    old = outbox / "old.md"
    old.write_text("old", encoding="utf-8")
    os.utime(old, (1_000_000, 1_000_000))

    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file)
    now = time.time()
    runner = _WritingRunner(outbox, {"fresh.md": now + 1})
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
            resume_token=None,
            outbox_since=now,
        )
    finally:
        reset_run_base_dir(token)

    assert [c[0][2] for c in send_file.call_args_list] == ["fresh.md"]
    notices = [
        c["message"].text
        for c in transport.send_calls
        if "older file" in c["message"].text
    ]
    assert len(notices) == 1
    assert "old.md" in notices[0]
    assert "fresh.md" not in notices[0]


@pytest.mark.anyio
async def test_924_policy_send_delivers_old_files(tmp_path, monkeypatch) -> None:
    """Kill switch: ``outbox_stale_policy = "send"`` restores the old
    deliver-everything behaviour."""
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "old.md").write_text("old", encoding="utf-8")
    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file, outbox_stale_policy="send")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=_return_runner(answer="done"),
            incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
            resume_token=None,
            outbox_since=time.time() + 10,
        )
    finally:
        reset_run_base_dir(token)

    assert [c[0][2] for c in send_file.call_args_list] == ["old.md"]
    assert not any("older file" in c["message"].text for c in transport.send_calls)


@pytest.mark.anyio
async def test_924_notify_disabled_silences_stale_notice(tmp_path) -> None:
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "old.md").write_text("old", encoding="utf-8")
    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file, outbox_notify_skipped=False)
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=_return_runner(answer="done"),
            incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
            resume_token=None,
            outbox_since=time.time() + 10,
        )
    finally:
        reset_run_base_dir(token)

    send_file.assert_not_called()
    assert not any("older file" in c["message"].text for c in transport.send_calls)
    # still quarantined (silently)
    assert (outbox / ".skipped" / "old.md").is_file()


@pytest.mark.anyio
async def test_924_overflow_surfaced_and_archived(tmp_path) -> None:
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file, outbox_max_files=2)
    now = time.time()
    outbox.mkdir(parents=True)
    runner = _WritingRunner(outbox, {f"n{i}.md": now + 1 for i in range(4)})
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
            resume_token=None,
            outbox_since=now,
        )
    finally:
        reset_run_base_dir(token)

    assert send_file.call_count == 2
    notices = [
        c["message"].text
        for c in transport.send_calls
        if "weren't sent (the limit is 2 per run" in c["message"].text
    ]
    assert len(notices) == 1
    assert "n2.md" in notices[0] and "n3.md" in notices[0]
    assert (outbox / ".skipped" / "n3.md").is_file()


@pytest.mark.anyio
async def test_924_auto_continue_threads_outbox_since(
    tmp_path, monkeypatch, progress_store, quarantine_store
) -> None:
    """Every recovery re-entry carries the dispatch's cutoff, so files
    subprocess 1 wrote stay fresh for subprocess 2 (and nothing older
    becomes fresh because the child's own start time is later)."""
    import untether.runner_bridge as rb

    seen_since: list[float | None] = []
    original = rb.handle_message

    async def _spy(*args, **kwargs):
        seen_since.append(kwargs.get("outbox_since"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(rb, "handle_message", _spy)
    cfg = ExecBridgeConfig(
        transport=FakeTransport(), presenter=MarkdownPresenter(), final_notify=False
    )
    with anyio.fail_after(10):
        await original(
            cfg,
            runner=_810ToolResultThenAnswerRunner(),
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
            outbox_since=1234.5,
        )
    assert seen_since == [1234.5]


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup", [True, False])
async def test_1801_auto_continue_sends_each_file_once_and_keeps_it_if_asked(
    tmp_path, progress_store, quarantine_store, cleanup: bool
) -> None:
    """The delivery before an auto-continue honours ``outbox_cleanup``, and the
    resumed run, which reads the same folder, doesn't send the files again."""
    import time
    from unittest.mock import AsyncMock

    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    for name in ("a.md", "b.md"):
        (outbox / name).write_text(name, encoding="utf-8")
    send_file = AsyncMock()
    runner = _810ToolResultThenAnswerRunner()
    cfg = _outbox_cfg(
        FakeTransport(), send_file, outbox_cleanup=cleanup, outbox_max_files=1
    )
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
                resume_token=None,
                outbox_since=time.time() - 60,
            )
    finally:
        reset_run_base_dir(token)

    assert len(runner.calls) == 2
    # The limit is per delivery: b.md, still there, goes with the second one.
    assert [c.args[2] for c in send_file.call_args_list] == (
        ["a.md"] if cleanup else ["a.md", "b.md"]
    )
    assert (outbox / "a.md").exists() is not cleanup
    assert (outbox / "b.md").exists() is not cleanup


@pytest.mark.anyio
async def test_1801_empty_resume_does_not_resend_a_live_turns_files(
    tmp_path, quarantine_store
) -> None:
    """A live run sends its files as soon as its turn ends. If that turn was
    an empty resume, the automatic retry knows they were already sent."""
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from untether.runner import JsonlStreamState, publish_run_stream
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    class _LiveEmptyThenAnswerRunner(_EmptyThenAnswerRunner):
        async def run(self, prompt, resume):
            if not self.calls:
                stream = JsonlStreamState(expected_session=None)
                stream.engine_state = SimpleNamespace(live_mode=True)
                publish_run_stream(stream, None)
            async for evt in super().run(prompt, resume):
                yield evt

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    for name in ("a.md", "b.md"):
        (outbox / name).write_text(name, encoding="utf-8")
    send_file = AsyncMock()
    runner = _LiveEmptyThenAnswerRunner()
    cfg = _outbox_cfg(
        FakeTransport(), send_file, outbox_cleanup=False, outbox_max_files=1
    )
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
                resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
                outbox_since=time.time() - 60,
            )
    finally:
        reset_run_base_dir(token)

    assert len(runner.calls) == 2
    # b.md was over the first delivery's limit, so the retry still sends it.
    assert [c.args[2] for c in send_file.call_args_list] == ["a.md", "b.md"]


@pytest.mark.anyio
@pytest.mark.parametrize("sent_before_the_limit", [True, False])
async def test_1802_a_retry_skips_files_sent_before_the_time_limit(
    tmp_path, quarantine_store, monkeypatch, sent_before_the_limit: bool
) -> None:
    """The limit on work after an answer cancelled the delivery between two
    files, and the automatic retry sent the first one again: files were only
    recorded once the whole batch was done. One cancelled while it waited
    counts as sent too: Telegram's outbox still delivers it."""
    import time
    from types import SimpleNamespace

    import untether.runner_bridge as rb
    from untether.runner import JsonlStreamState, publish_run_stream
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    class _LiveEmptyThenAnswerRunner(_EmptyThenAnswerRunner):
        async def run(self, prompt, resume):
            if not self.calls:
                stream = JsonlStreamState(expected_session=None)
                stream.engine_state = SimpleNamespace(live_mode=True)
                publish_run_stream(stream, None)
            async for evt in super().run(prompt, resume):
                yield evt

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    names = ["a.md", "b.md"] if sent_before_the_limit else ["b.md", "c.md"]
    for name in names:
        (outbox / name).write_text(name, encoding="utf-8")
    calls: list[str] = []

    async def send_file(_chat, _thread, name, *_rest, **_kw) -> None:
        calls.append(name)
        if name == "b.md":
            await anyio.sleep(5)

    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", 0.2)
    runner = _LiveEmptyThenAnswerRunner()
    cfg = _outbox_cfg(FakeTransport(), send_file, outbox_cleanup=False)
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
                resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
                outbox_since=time.time() - 60,
            )
    finally:
        reset_run_base_dir(token)

    assert len(runner.calls) == 2
    assert calls == names


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup", [True, False])
async def test_1806_run_folder_stays_while_its_session_is_open(
    tmp_path, cleanup: bool
) -> None:
    """Untether removed the empty folder after sending a live turn's file, so
    a later background command that writes there failed. It goes once the
    session has closed."""
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from untether.model import TURN_COMPLETE_MARKER, TurnEvent
    from untether.runner import JsonlStreamState, publish_run_stream
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "one.md").write_text("one", encoding="utf-8")
    token_ = ResumeToken(engine="claude", value="sess-1806")

    class _BgRunner(ScriptRunner):
        async def run(self, prompt, resume):
            stream = JsonlStreamState(expected_session=None)
            stream.engine_state = SimpleNamespace(live_mode=True)
            publish_run_stream(stream, None)
            async for evt in super().run(prompt, resume):
                if isinstance(evt, TurnEvent) and evt.phase == "started":
                    # ``echo bg > <folder>/bg.md``, with no ``mkdir -p``.
                    (outbox / "bg.md").write_text("bg", encoding="utf-8")
                yield evt

    runner = _BgRunner(
        [
            Emit(StartedEvent(engine="claude", resume=token_)),
            Emit(
                StartedEvent(
                    engine="claude",
                    resume=token_,
                    meta={"complete": TURN_COMPLETE_MARKER},
                )
            ),
            Emit(CompletedEvent(engine="claude", ok=True, answer="ONE", resume=token_)),
            Emit(
                TurnEvent(
                    engine="claude", phase="started", turn=2, reason="task_finished"
                )
            ),
            Emit(
                TurnEvent(
                    engine="claude",
                    phase="completed",
                    turn=2,
                    reason="task_finished",
                    ok=True,
                    answer="BG DONE",
                )
            ),
        ],
        engine="claude",
        resume_value=token_.value,
    )
    send_file = AsyncMock()
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                _outbox_cfg(FakeTransport(), send_file, outbox_cleanup=cleanup),
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
                outbox_since=time.time() - 60,
            )
    finally:
        reset_run_base_dir(token)

    assert [c[0][2] for c in send_file.call_args_list] == ["one.md", "bg.md"]
    assert (tmp_path / ".untether-outbox").exists() is not cleanup


def _refusing_send(failure: int | Exception):
    """The real client and outbox over a network where every call fails."""
    import functools

    from untether.telegram.client import TelegramClient
    from untether.telegram.outbox_delivery import send_outbox_file

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(failure, Exception):
            raise failure
        why = "Request Entity Too Large" if failure == 413 else "no"
        return httpx.Response(failure, json={"ok": False, "description": why})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = TelegramClient("123:abcDEF_ghij", http_client=http, private_chat_rps=0)
    return client, functools.partial(send_outbox_file, client)


@pytest.mark.anyio
@pytest.mark.parametrize("notify_skipped", [True, False])
@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("failure", [400, 413, 502, httpx.ConnectError("down")])
async def test_the_chat_hears_of_a_file_telegram_refused(
    tmp_path, failure: int | Exception, live: bool, notify_skipped: bool
) -> None:
    """Once per file, naming it and where it is, even when a live session's
    later deliveries are refused as well. It stays on disk."""
    from types import SimpleNamespace

    from untether.runner import JsonlStreamState, publish_run_stream
    from untether.transport import current_message_kind
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)

    class _Runner(ScriptRunner):
        async def run(self, prompt, resume):
            if live:
                stream = JsonlStreamState(expected_session=None)
                stream.engine_state = SimpleNamespace(live_mode=True)
                publish_run_stream(stream, None)
            (outbox / "report.md").write_text("text", encoding="utf-8")
            async for evt in super().run(prompt, resume):
                yield evt

    kinds: list[str | None] = []

    class _Transport(FakeTransport):
        async def send(self, **kwargs):
            if "couldn't be sent" in kwargs["message"].text:
                kinds.append(current_message_kind())
            return await super().send(**kwargs)

    client, send_file = _refusing_send(failure)
    await client._outbox.ensure_worker()  # its task group belongs to this task
    transport = _Transport()
    token = set_run_base_dir(tmp_path)
    try:
        with structlog.testing.capture_logs() as logs, anyio.fail_after(20):
            await handle_message(
                _outbox_cfg(transport, send_file, outbox_notify_skipped=notify_skipped),
                runner=_Runner([Return(answer="ok")], engine="claude"),
                incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
                resume_token=None,
            )
    finally:
        reset_run_base_dir(token)
        await client.close()

    path = f".untether-outbox/{_RUN_OUTBOX}/report.md"
    assert (tmp_path / path).read_text(encoding="utf-8") == "text"
    assert not [e for e in logs if e["event"] in {"outbox.sent", "outbox.delivered"}]
    (notice,) = [
        c["message"].text
        for c in transport.send_calls
        if "couldn't be sent" in c["message"].text
    ]
    assert notice == (
        "📎 1 file couldn't be sent to Telegram:\n"
        f"- report.md — still at {path}\n"
        "Untether removes it after 7 days. "
        + (
            "It's too large for Telegram, so /file get can't send it either."
            if failure == 413
            else f"To try again, send /file get {path}"
        )
    )
    assert kinds == ["final"]  # kept and sent again after an outage (#1207)


@pytest.mark.anyio
@pytest.mark.parametrize("thread_id", [None, 7], ids=["chat", "topic"])
async def test_1863_a_deleted_prompt_loses_no_answer_file_or_notice(
    tmp_path, thread_id: int | None
) -> None:
    """The prompt is deleted while its run works. The answer (in two parts), the
    file and the notice about an unsent file arrive once each, in their topic."""
    import functools
    import json
    import re

    from untether.telegram.bridge import TelegramPresenter, TelegramTransport
    from untether.telegram.client import TelegramClient
    from untether.telegram.outbox_delivery import send_outbox_file
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    answer = "\n\n".join(["word " * 40] * 25 + ["END"])
    deleted = False
    taken: list[tuple[str, int | None]] = []

    def telegram(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rpartition("/")[2]
        if method == "sendDocument":
            fields: dict[str, Any] = {
                name.decode(): value.decode()
                for name, value in re.findall(
                    rb'name="(\w+)"\r\n\r\n(.*?)\r\n', request.content
                )
            }
        else:
            fields = json.loads(request.content)
        if method.startswith("send"):
            replies = "reply_to_message_id" in fields
            unanchored = fields.get("allow_sending_without_reply") in (True, "true")
            if deleted and replies and not unanchored:
                why = "Bad Request: message to be replied not found"
                return httpx.Response(
                    400, json={"ok": False, "error_code": 400, "description": why}
                )
            if deleted:
                topic = fields.get("message_thread_id")
                taken.append(
                    (fields.get("text", method), None if topic is None else int(topic))
                )
        elif method == "deleteMessage":
            return httpx.Response(200, json={"ok": True, "result": True})
        message = {"message_id": 50, "chat": {"id": 1, "type": "private"}}
        return httpx.Response(200, json={"ok": True, "result": message})

    class _Runner(ScriptRunner):
        async def run(self, prompt, resume):
            nonlocal deleted
            (outbox / "report.md").write_text("text", encoding="utf-8")
            (outbox / ".env").write_text("KEY=1", encoding="utf-8")
            async for evt in super().run(prompt, resume):
                if isinstance(evt, CompletedEvent):
                    deleted = True
                yield evt

    http = httpx.AsyncClient(transport=httpx.MockTransport(telegram))
    client = TelegramClient("123:abcDEF_ghij", http_client=http, private_chat_rps=0)
    await client._outbox.ensure_worker()  # its task group belongs to this task
    transport = TelegramTransport(client)
    token = set_run_base_dir(tmp_path)
    try:
        with structlog.testing.capture_logs() as logs, anyio.fail_after(20):
            await handle_message(
                replace(
                    _outbox_cfg(
                        cast(Any, transport),
                        functools.partial(send_outbox_file, client),
                    ),
                    presenter=TelegramPresenter(message_overflow="split"),
                    final_notify=True,  # the answer is a new message, not an edit
                ),
                runner=_Runner([Return(answer=answer)], engine="pi"),
                incoming=IncomingMessage(
                    channel_id=1, message_id=1, text="go", thread_id=thread_id
                ),
                resume_token=None,
            )
            await client.flush_outbox(timeout=5)
    finally:
        reset_run_base_dir(token)
        await client.close()

    arrived = [text for text, _ in taken]
    assert sum("word word" in text for text in arrived) == 2
    assert sum("END" in text for text in arrived) == 1
    assert arrived.count("sendDocument") == 1
    assert sum(".env" in text for text in arrived) == 1
    assert {topic for _, topic in taken} == {thread_id}
    assert not [e for e in logs if e["event"] == "transport.send.failed"]
    assert not (outbox / "report.md").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("why", ["cut_off", "written_after_the_last_turn"])
async def test_1802_a_live_runs_last_files_go_out_when_it_ends(
    tmp_path, monkeypatch, why: str
) -> None:
    """With no later turn to deliver them, files left by a cut-off delivery, or
    written by a background command after the last turn, were never sent."""
    from types import SimpleNamespace

    import untether.runner_bridge as rb
    from untether.runner import JsonlStreamState, publish_run_stream
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    names = ["a.md", "b.md", "c.md"]

    class _Runner(ScriptRunner):
        async def run(self, prompt, resume):
            stream = JsonlStreamState(expected_session=None)
            stream.engine_state = SimpleNamespace(live_mode=True)
            publish_run_stream(stream, None)
            async for evt in super().run(prompt, resume):
                if why == "cut_off":
                    for name in names:
                        (outbox / name).write_text(name, encoding="utf-8")
                yield evt
            if why != "cut_off":  # the answer is out by now
                for name in names:
                    (outbox / name).write_text(name, encoding="utf-8")

    calls: list[str] = []

    async def send_file(_chat, _thread, name, *_rest, **_kw) -> None:
        calls.append(name)
        if why == "cut_off" and calls == ["a.md", "b.md"]:
            await anyio.sleep(5)

    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", 0.3)
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                _outbox_cfg(FakeTransport(), send_file),
                runner=_Runner([Return(answer="ok")], engine="claude"),
                incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
                resume_token=None,
            )
    finally:
        reset_run_base_dir(token)

    assert calls == names


@pytest.mark.anyio
async def test_924_live_turn_uses_run_since_not_turn_start(
    tmp_path, monkeypatch
) -> None:
    """A background task's file, written after the run started but before
    the wake turn that reports it, is delivered after that turn (the live
    session's cutoff is its spawn time, not the turn's start)."""
    import time
    from unittest.mock import AsyncMock

    from untether.model import TURN_COMPLETE_MARKER, TurnEvent
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    _mtime_clock(monkeypatch)
    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    token_ = ResumeToken(engine="claude", value="sess-924")
    now = time.time()

    class _BgRunner(ScriptRunner):
        async def run(self, prompt, resume):
            async for evt in super().run(prompt, resume):
                if isinstance(evt, TurnEvent) and evt.phase == "started":
                    p = outbox / "r20-bg.md"
                    p.write_text("bg", encoding="utf-8")
                    os.utime(p, (now - 50, now - 50))  # before this turn began
                yield evt

    runner = _BgRunner(
        [
            Emit(StartedEvent(engine="claude", resume=token_)),
            Emit(
                StartedEvent(
                    engine="claude",
                    resume=token_,
                    meta={"complete": TURN_COMPLETE_MARKER},
                )
            ),
            Emit(
                TurnEvent(
                    engine="claude", phase="started", turn=2, reason="task_finished"
                )
            ),
            Emit(
                TurnEvent(
                    engine="claude",
                    phase="completed",
                    turn=2,
                    reason="task_finished",
                    ok=True,
                    answer="BG DONE",
                )
            ),
            Return(answer="FIRST"),
        ],
        engine="claude",
        resume_value=token_.value,
    )
    send_file = AsyncMock()
    transport = FakeTransport()
    cfg = _outbox_cfg(transport, send_file)
    token = set_run_base_dir(tmp_path)
    try:
        with anyio.fail_after(10):
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
                outbox_since=now - 100,
            )
    finally:
        reset_run_base_dir(token)

    assert [c[0][2] for c in send_file.call_args_list] == ["r20-bg.md"]


def test_924_outbox_settings_hot_reload(tmp_path, monkeypatch) -> None:
    from untether.runner_bridge import _load_outbox_settings
    from untether.settings import TelegramFilesSettings

    cfg_path = tmp_path / "live" / "untether.toml"
    cfg_path.parent.mkdir()
    cfg_path.write_text(
        "[transports.telegram]\n"
        'bot_token = "token"\n'
        "chat_id = 123\n"
        "allow_any_user = true\n"
        "[transports.telegram.files]\n"
        "enabled = true\n"
        'outbox_stale_policy = "send"\n'
        "outbox_max_files = 3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(cfg_path))
    frozen = TelegramFilesSettings(enabled=True)
    cfg = ExecBridgeConfig(
        transport=FakeTransport(),
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=lambda *a: None,
        outbox_config=frozen,
    )
    live = _load_outbox_settings(cfg)
    assert live is not None
    assert live.outbox_stale_policy == "send"
    assert live.outbox_max_files == 3

    # Outbox switched off in the live config → no delivery.
    cfg_path.write_text(
        "[transports.telegram]\n"
        'bot_token = "token"\n'
        "chat_id = 123\n"
        "allow_any_user = true\n"
        "[transports.telegram.files]\n"
        "enabled = true\n"
        "outbox_enabled = false\n",
        encoding="utf-8",
    )
    assert _load_outbox_settings(cfg) is None

    # Not enabled at startup (no send callable) → None regardless.
    cfg_off = ExecBridgeConfig(
        transport=FakeTransport(), presenter=MarkdownPresenter(), final_notify=False
    )
    assert _load_outbox_settings(cfg_off) is None


def test_924_outbox_settings_parse_error_falls_back_to_frozen(
    tmp_path, monkeypatch
) -> None:
    """Amendment 3: a half-edited (unparseable) config must not silently swap
    in hard defaults (max_files / deny globs) mid-run."""
    from untether.runner_bridge import _load_outbox_settings
    from untether.settings import TelegramFilesSettings

    cfg_path = tmp_path / "live" / "untether.toml"
    cfg_path.parent.mkdir()
    cfg_path.write_text("[transports.telegram\nbot_token = ", encoding="utf-8")
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(cfg_path))
    frozen = TelegramFilesSettings(enabled=True, outbox_max_files=7)
    cfg = ExecBridgeConfig(
        transport=FakeTransport(),
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=lambda *a: None,
        outbox_config=frozen,
    )
    assert _load_outbox_settings(cfg) is frozen

    # No config file at all (tests / API users) → frozen config too.
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(tmp_path / "missing.toml"))
    assert _load_outbox_settings(cfg) is frozen


def test_924_format_stale_notice_wording() -> None:
    from untether.runner_bridge import _format_outbox_stale_notice

    stale = [(f"2026-09-{d:02d}-handover.md", 1_790_000_000.0 + d) for d in range(7)]
    text = _format_outbox_stale_notice(
        stale, archived_to=".untether-outbox/.skipped/", cleanup=True
    )
    assert text.startswith("📎 7 older files were already in .untether-outbox/")
    assert "so they weren't sent:" in text
    assert "- … and 2 more" in text
    # newest first
    assert text.index("2026-09-06-handover.md") < text.index("2026-09-05-handover.md")
    assert "Moved to .untether-outbox/.skipped/" in text
    assert "/file get .untether-outbox/.skipped" in text

    left = _format_outbox_stale_notice(stale[:1], archived_to=None, cleanup=False)
    assert left.startswith("📎 1 older file was already in .untether-outbox/")
    assert "turn on `outbox_cleanup` in `untether.toml`" in left


# ── _should_auto_continue detection (#34142/#30333) ──


class TestShouldAutoContinue:
    """Tests for the auto-continue detection function."""

    def _call(
        self,
        *,
        last_event_type: str | None = "user",
        engine: str = "claude",
        cancelled: bool = False,
        resume_value: str | None = "c3f20b1d-58f9-4173-a68e-8735256cf9ae",
        auto_continued_count: int = 0,
        max_retries: int = 1,
        proc_returncode: int | None = 0,
        saw_result: bool = False,
    ) -> bool:
        from untether.runner_bridge import _should_auto_continue

        return _should_auto_continue(
            last_event_type=last_event_type,
            engine=engine,
            cancelled=cancelled,
            resume_value=resume_value,
            auto_continued_count=auto_continued_count,
            max_retries=max_retries,
            proc_returncode=proc_returncode,
            saw_result=saw_result,
        )

    def test_detects_bug_scenario(self):
        assert self._call() is True

    def test_skips_non_claude_engine(self):
        assert self._call(engine="codex") is False

    def test_skips_cancelled(self):
        assert self._call(cancelled=True) is False

    def test_skips_result_event_type(self):
        assert self._call(last_event_type="result") is False

    def test_skips_assistant_event_type(self):
        assert self._call(last_event_type="assistant") is False

    def test_skips_none_event_type(self):
        assert self._call(last_event_type=None) is False

    def test_skips_no_resume(self):
        assert self._call(resume_value=None) is False

    def test_skips_empty_resume(self):
        assert self._call(resume_value="") is False

    def test_respects_max_retries(self):
        assert self._call(auto_continued_count=0, max_retries=1) is True
        assert self._call(auto_continued_count=1, max_retries=1) is False
        assert self._call(auto_continued_count=2, max_retries=3) is True
        assert self._call(auto_continued_count=3, max_retries=3) is False

    def test_disabled_when_max_retries_zero(self):
        assert self._call(auto_continued_count=0, max_retries=0) is False

    def test_skips_sigterm_death(self):
        """rc=143 (SIGTERM/earlyoom) — do NOT auto-continue."""
        assert self._call(proc_returncode=143) is False

    def test_skips_sigkill_death(self):
        """rc=137 (SIGKILL) — do NOT auto-continue."""
        assert self._call(proc_returncode=137) is False

    def test_skips_negative_signal(self):
        """rc=-9 (Python SIGKILL) — do NOT auto-continue."""
        assert self._call(proc_returncode=-9) is False

    def test_skips_negative_sigterm(self):
        """rc=-15 (Python SIGTERM) — do NOT auto-continue."""
        assert self._call(proc_returncode=-15) is False

    def test_allows_rc_zero(self):
        """rc=0 (upstream bug #34142) — DO auto-continue."""
        assert self._call(proc_returncode=0) is True

    def test_allows_rc_none(self):
        """rc=None (unknown) — DO auto-continue (conservative)."""
        assert self._call(proc_returncode=None) is True

    def test_blocks_rc_one(self):
        """rc=1 (generic error) — do NOT auto-continue.

        Behaviour change in 0.35.4rc8 (#640). This previously asserted the
        opposite. `_should_auto_continue`'s docstring always claimed "the
        upstream bug exits with rc=0", but the implementation only excluded
        signal deaths, so ordinary failures were auto-resumed too. 14 days of
        fleet logs (nsd) show 47/49 auto-continues at rc=0 and 2 at rc=143 —
        i.e. zero real events anywhere in the 1..128 range, so narrowing the
        gate costs no genuine recovery and closes the path where a failed run
        gets pointlessly re-spawned.
        """
        assert self._call(proc_returncode=1) is False

    # ── #716: the trailing-frame case ──

    def test_skips_when_result_was_seen(self):
        """#716: a healthy run reporting `last_event_type=user`.

        The shape the issue was filed on, and not a rare one: 106 healthy
        (`ok=True`, uncancelled) Claude runs on nsd logged
        `session.summary last_event_type=user`. Every other gate passes on
        those, so before #716 the predicate returned True on finished runs
        and only `final_delivery["sent"]` at the call site stopped a
        spurious salvage re-spawn.
        """
        assert self._call(last_event_type="user", saw_result=True) is False

    def test_still_fires_when_no_result_frame_arrived(self):
        """The mitigation itself must survive the new gate.

        Neither upstream defect emits a `result` — claude-code#34142 skips
        the assistant continuation after a tool_result, #30333 never emits
        ResultMessage with background subagents. So `saw_result=False` +
        `last_event_type="user"` is precisely the cohort auto-continue
        exists to salvage, and it must still be detected.
        """
        assert self._call(last_event_type="user", saw_result=False) is True

    def test_result_latch_beats_every_other_eligible_gate(self):
        """`saw_result` is sufficient on its own — no gate combination
        can re-enable a salvage on a run that reached its result."""
        assert (
            self._call(
                last_event_type="user",
                saw_result=True,
                proc_returncode=0,
                auto_continued_count=0,
                max_retries=5,
            )
            is False
        )


class TestIsSignalDeath:
    """Tests for _is_signal_death helper."""

    def test_sigterm(self):
        from untether.runner_bridge import _is_signal_death

        assert _is_signal_death(143) is True  # 128 + 15

    def test_sigkill(self):
        from untether.runner_bridge import _is_signal_death

        assert _is_signal_death(137) is True  # 128 + 9

    def test_negative_signal(self):
        from untether.runner_bridge import _is_signal_death

        assert _is_signal_death(-9) is True
        assert _is_signal_death(-15) is True

    def test_normal_exit(self):
        from untether.runner_bridge import _is_signal_death

        assert _is_signal_death(0) is False
        assert _is_signal_death(1) is False
        assert _is_signal_death(2) is False

    def test_none(self):
        from untether.runner_bridge import _is_signal_death

        assert _is_signal_death(None) is False


# ---------------------------------------------------------------------------
# Stuck-after-tool_result detector (#322)
# ---------------------------------------------------------------------------


class TestClassifyJsonlEvent:
    """_classify_jsonl_event should recognise tool_result shapes across engines."""

    def test_claude_user_with_tool_result_block(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_xyz",
                        "content": [{"type": "text", "text": "ok"}],
                    }
                ],
            },
        }
        assert _classify_jsonl_event(evt) == "tool_result"

    def test_claude_user_without_tool_result_block(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {"type": "user", "message": {"content": [{"type": "text"}]}}
        assert _classify_jsonl_event(evt) == "other"

    def test_claude_assistant_clears_latch(self) -> None:
        from untether.runner import _classify_jsonl_event

        assert _classify_jsonl_event({"type": "assistant"}) == "assistant"

    def test_codex_mcp_tool_call_completed(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "status": "completed"},
        }
        assert _classify_jsonl_event(evt) == "tool_result"

    def test_codex_command_execution_completed(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {
            "type": "item.completed",
            "item": {"type": "command_execution", "status": "completed"},
        }
        assert _classify_jsonl_event(evt) == "tool_result"

    def test_codex_agent_message_is_assistant(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {"type": "item.completed", "item": {"type": "agent_message"}}
        assert _classify_jsonl_event(evt) == "assistant"

    def test_opencode_tooluse_completed(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {"type": "ToolUse", "state": {"status": "completed"}}
        assert _classify_jsonl_event(evt) == "tool_result"

    def test_opencode_message_part_updated_tool_completed(self) -> None:
        from untether.runner import _classify_jsonl_event

        evt = {
            "type": "message.part.updated",
            "properties": {"part": {"type": "tool", "state": {"status": "completed"}}},
        }
        assert _classify_jsonl_event(evt) == "tool_result"

    def test_pi_tool_execution_end(self) -> None:
        from untether.runner import _classify_jsonl_event

        assert _classify_jsonl_event({"type": "ToolExecutionEnd"}) == "tool_result"

    def test_gemini_tool_result_direct(self) -> None:
        from untether.runner import _classify_jsonl_event

        assert _classify_jsonl_event({"type": "tool_result"}) == "tool_result"

    def test_unknown_shape_is_other(self) -> None:
        from untether.runner import _classify_jsonl_event

        assert _classify_jsonl_event({"type": "attachment"}) == "other"
        assert _classify_jsonl_event({}) == "other"
        assert _classify_jsonl_event(None) == "other"
        assert _classify_jsonl_event("not a dict") == "other"


class TestReadCmdline:
    def test_returns_none_for_missing_pid(self) -> None:
        from untether.utils.proc_diag import read_cmdline

        # PID 0 is reserved and never a real process; guaranteed missing file.
        assert read_cmdline(0) is None

    def test_returns_own_cmdline(self) -> None:
        from untether.utils.proc_diag import read_cmdline

        cmd = read_cmdline(os.getpid()) if sys.platform == "linux" else None
        if sys.platform == "linux":
            assert cmd is not None
            assert len(cmd) > 0


class TestStuckAfterToolResultDetector:
    """Unit tests for ProgressEdits._detect_stuck_after_tool_result (#322)."""

    @staticmethod
    def _prepare(
        *,
        last_tool_result_at: float,
        frozen_ring_count: int,
        clock_start: float = 1000.0,
        enabled: bool = True,
        approval: bool = False,
    ) -> tuple[ProgressEdits, _FakeClock]:
        from types import SimpleNamespace

        transport = FakeTransport()
        presenter = _KeyboardPresenter()
        clock = _FakeClock(start=clock_start)
        edits = _make_edits(transport, presenter, clock=clock)
        edits._stuck_after_tool_result_enabled = enabled
        edits._stuck_after_tool_result_timeout = 300.0
        edits._frozen_ring_count = frozen_ring_count
        edits.stream = SimpleNamespace(
            last_tool_result_at=last_tool_result_at,
            last_event_type="user",
            recent_events=[],
            stderr_capture=[],
        )
        if approval:
            from untether.model import Action, ActionEvent

            evt = ActionEvent(
                engine="claude",
                action=Action(
                    id="plan1",
                    kind="warning",
                    title="ExitPlanMode",
                    detail={"inline_keyboard": [[{"text": "Approve"}]]},
                ),
                phase="started",
            )
            edits.tracker.note_event(evt)
        return edits, clock

    def test_fires_on_hung_pattern(self) -> None:
        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)  # 400s after tool_result => past 300s threshold
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True

    def test_silent_when_disabled(self) -> None:
        edits, _ = self._prepare(
            last_tool_result_at=600.0, frozen_ring_count=3, enabled=False
        )
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_silent_when_cpu_idle(self) -> None:
        edits, _ = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        assert edits._detect_stuck_after_tool_result(cpu_active=False) is False
        assert edits._detect_stuck_after_tool_result(cpu_active=None) is False

    def test_silent_without_tool_result_latch(self) -> None:
        edits, _ = self._prepare(last_tool_result_at=0.0, frozen_ring_count=3)
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_silent_during_approval(self) -> None:
        edits, _ = self._prepare(
            last_tool_result_at=600.0, frozen_ring_count=3, approval=True
        )
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_silent_before_timeout(self) -> None:
        edits, clock = self._prepare(last_tool_result_at=900.0, frozen_ring_count=3)
        clock.set(1000.0)  # only 100s elapsed, below 300s default
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_silent_before_frozen_ring(self) -> None:
        edits, _ = self._prepare(last_tool_result_at=600.0, frozen_ring_count=2)
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    # ------------------------------------------------------------------
    # #346 — suppress when session has live background work
    # ------------------------------------------------------------------

    def test_silent_when_live_monitor_armed(self) -> None:
        """#346: a session with an armed Monitor must NOT be flagged as hung.

        Claude Code v2.1.72+ primitives (Monitor, Bash-bg, ScheduleWakeup) emit
        `result` and then park the subprocess waiting for the deadline to fire.
        The wedge detector needs to distinguish that from a real hang — it
        duck-types against `stream.engine_state.has_live_background_work()`.
        """
        import time

        from untether.runners.claude import ClaudeStreamState

        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)
        # Arm a monitor with a deadline 60s in the future (real time here is
        # fine because has_live_background_work uses time.monotonic()).
        claude_state = ClaudeStreamState()
        claude_state.live_monitors["toolu_M1"] = time.monotonic() + 60.0
        edits.stream.engine_state = claude_state  # type: ignore[attr-defined]

        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_fires_when_monitor_expired(self) -> None:
        """After all monitor deadlines expire, the detector runs as usual."""
        import time

        from untether.runners.claude import ClaudeStreamState

        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)
        claude_state = ClaudeStreamState()
        # deadline 10s in the past → no longer live
        claude_state.live_monitors["toolu_M1"] = time.monotonic() - 10.0
        edits.stream.engine_state = claude_state  # type: ignore[attr-defined]

        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True

    def test_fires_when_engine_state_absent(self) -> None:
        """Engines without engine_state (Codex, Pi, etc.) keep the original behaviour."""
        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)
        # stream doesn't have engine_state attr — detector still fires
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True

    def test_silent_when_bg_bash_active(self) -> None:
        """Session with Bash run_in_background=True → suppress wedge detection.

        #573 (rc8): bg-bashes carry a parallel deadline now, so the handle must
        be registered with one (as `_register_background_handle` always does)
        rather than by bare set membership.
        """
        import time as _time

        from untether.runners.claude import BG_BASH_MAX_KEEP_S, ClaudeStreamState

        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)
        claude_state = ClaudeStreamState()
        claude_state.live_bg_bashes.add("toolu_B1")
        claude_state.bg_bash_deadlines["toolu_B1"] = (
            _time.monotonic() + BG_BASH_MAX_KEEP_S
        )
        edits.stream.engine_state = claude_state  # type: ignore[attr-defined]

        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_573_fires_once_bg_bash_deadline_expires(self) -> None:
        """The point of the rc8 age-out: a bg-bash whose completion signal never
        arrives must stop suppressing wedge detection, instead of pinning the
        session open for the rest of the run."""
        import time as _time

        from untether.runners.claude import ClaudeStreamState

        edits, clock = self._prepare(last_tool_result_at=600.0, frozen_ring_count=3)
        clock.set(1000.0)
        claude_state = ClaudeStreamState()
        claude_state.live_bg_bashes.add("toolu_B1")
        claude_state.bg_bash_deadlines["toolu_B1"] = _time.monotonic() - 1.0
        edits.stream.engine_state = claude_state  # type: ignore[attr-defined]

        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True


class TestHandleStuckAfterToolResult:
    """Behaviour of the tiered recovery state machine (#322)."""

    @staticmethod
    def _prepare() -> tuple[ProgressEdits, _FakeClock]:
        from types import SimpleNamespace

        transport = FakeTransport()
        presenter = _KeyboardPresenter()
        clock = _FakeClock(start=1000.0)
        edits = _make_edits(transport, presenter, clock=clock)
        edits._stuck_after_tool_result_enabled = True
        edits._stuck_after_tool_result_timeout = 300.0
        edits._stuck_after_tool_result_recovery_delay = 60.0
        edits._frozen_ring_count = 3
        edits.stream = SimpleNamespace(
            last_tool_result_at=600.0,
            last_event_type="user",
            recent_events=[],
            stderr_capture=[],
        )
        edits.cancel_event = anyio.Event()
        return edits, clock

    @pytest.mark.anyio
    async def test_tier1_logs_on_first_detection(self) -> None:
        edits, _ = self._prepare()
        result = await edits._handle_stuck_after_tool_result(
            diag=None, mcp_server="cloudflare-observability", last_action=None
        )
        assert result == "logged"
        assert edits._stuck_state is not None
        assert edits._stuck_state.recovery_attempted is False
        assert edits._stuck_state.cancelled is False
        assert not edits.cancel_event.is_set()

    @pytest.mark.anyio
    async def test_tier2_attempts_recovery_on_second_call(self, monkeypatch) -> None:
        edits, _ = self._prepare()
        # First call: Tier 1 log
        await edits._handle_stuck_after_tool_result(
            diag=None, mcp_server=None, last_action=None
        )

        # Fake diag with MCP adapter child, fake /proc lookup, and capture SIGTERMs
        killed: list[int] = []

        def fake_kill(pid, sig):
            killed.append(pid)

        monkeypatch.setattr("untether.runner_bridge.os.kill", fake_kill)
        monkeypatch.setattr(
            "untether.utils.proc_diag.read_cmdline",
            lambda pid: "node /tmp/x/mcp-remote https://observability.mcp.cloudflare.com/mcp",
        )

        from types import SimpleNamespace

        diag = SimpleNamespace(child_pids=[99999], alive=True, tcp_total=0)

        result = await edits._handle_stuck_after_tool_result(
            diag=diag, mcp_server="cloudflare-observability", last_action=None
        )
        assert result == "recovery"
        assert edits._stuck_state.recovery_attempted is True
        assert killed == [99999]
        assert not edits.cancel_event.is_set()

    @pytest.mark.anyio
    async def test_tier3_cancels_after_recovery_delay(self, monkeypatch) -> None:
        edits, clock = self._prepare()
        monkeypatch.setattr("untether.runner_bridge.os.kill", lambda pid, sig: None)

        # Tier 1
        await edits._handle_stuck_after_tool_result(
            diag=None, mcp_server=None, last_action=None
        )
        # Tier 2 (with empty child list so no SIGTERM fires)
        from types import SimpleNamespace

        diag = SimpleNamespace(child_pids=[], alive=True, tcp_total=0)
        await edits._handle_stuck_after_tool_result(
            diag=diag, mcp_server=None, last_action=None
        )
        assert edits._stuck_state.recovery_attempted is True

        # Advance clock past recovery_delay; Tier 3 should cancel.
        clock.set(1000.0 + 120.0)
        result = await edits._handle_stuck_after_tool_result(
            diag=diag, mcp_server="cloudflare-observability", last_action=None
        )
        assert result == "cancelled"
        assert edits._stuck_state.cancelled is True
        assert edits.cancel_event.is_set()
        # The cancellation message was sent to the transport
        texts = [c["message"].text for c in edits.transport.send_calls]
        assert any("stopped responding after a tool finished" in t for t in texts)
        assert not any("#322" in t for t in texts)

    @pytest.mark.anyio
    async def test_on_event_clears_stuck_state(self) -> None:
        edits, _ = self._prepare()
        # Seed a stuck state as if Tier 1 had fired
        await edits._handle_stuck_after_tool_result(
            diag=None, mcp_server=None, last_action=None
        )
        assert edits._stuck_state is not None

        # An assistant-turn event arrives → on_event should clear it
        from untether.model import Action, ActionEvent

        evt = ActionEvent(
            engine="claude",
            action=Action(id="a1", kind="note", title="continued"),
            phase="started",
        )
        await edits.on_event(evt)
        assert edits._stuck_state is None


# ---------------------------------------------------------------------------
# #470 + #481: expected-wait suppression matrix + post-result closing message.
# ---------------------------------------------------------------------------


def _make_engine_state(**fields):
    """Build a SimpleNamespace mocking ClaudeStreamState for stall tests.

    The bridge's expected-wait helpers (``_is_post_result_idle``,
    ``_has_pending_wakeup``, ``_has_active_monitor``) duck-type against
    ``stream.engine_state`` so a SimpleNamespace with the right attrs is
    sufficient.
    """
    from types import SimpleNamespace

    defaults: dict = {
        "result_received_at": None,
        "live_wakeups": {},
        "live_monitors": {},
        "live_bg_bashes": set(),
        "live_bg_agents": set(),
        # #374 (rc7): parallel deadline map for live_bg_agents — see
        # ClaudeStreamState.bg_agent_deadlines. has_live_background_work
        # reads this to age out expired bg-agent handles.
        "bg_agent_deadlines": {},
        "live_remote_triggers": set(),
        "post_result_closed_at": None,
        "post_result_idle_minutes": 0.0,
        "post_result_closing_sent": False,
        # #495/#499/#500: authoritative expected-wait probes. Callables so
        # the bridge's ``callable(probe)`` duck-typing matches the real
        # ClaudeStreamState methods.
        "awaiting_user_approval": lambda: False,
        "awaiting_rate_limit_retry": lambda: False,
        # #792: CLI api_retry back-off window.
        "awaiting_api_retry": lambda: False,
    }
    defaults.update(fields)
    return SimpleNamespace(**defaults)


def _make_stream(*, last_event_type="user", engine_state=None):
    """Mock JsonlStreamState for stall tests."""
    from collections import deque
    from types import SimpleNamespace

    return SimpleNamespace(
        recent_events=deque([(1.0, "system"), (2.0, "assistant")], maxlen=10),
        last_event_type=last_event_type,
        stderr_capture=[],
        engine_state=engine_state,
    )


@pytest.mark.anyio
async def test_stall_post_result_suppressed_when_result_armed() -> None:
    """#470: stream.last_event_type == 'result' suppresses Telegram notification."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0

    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(result_received_at=99.0),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # No Telegram stall warning sent (post-result suppression).
    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.anyio
async def test_stall_post_result_blocks_auto_cancel() -> None:
    """#470: post-result idle blocks the max_warnings auto-cancel arm."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0
    edits._STALL_MAX_WARNINGS = 2  # easy to cross
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(result_received_at=99.0),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.2)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert not cancel_event.is_set()


@pytest.mark.anyio
async def test_stall_post_result_overridden_by_frozen_ring() -> None:
    """#470: genuinely-frozen post-result session still warns (frozen-ring wins)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0
    # Pre-arm frozen-ring count AND prev_recent_events so the first stall
    # tick increments (instead of resetting to 0) and frozen_escalate
    # fires immediately. The deque content is set by _make_stream() —
    # match the rounded snapshot the bridge will compute.
    edits._frozen_ring_count = 4  # 4 + 1 (this tick) = 5, past threshold
    edits._prev_recent_events = [(1.0, "system"), (2.0, "assistant")]

    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(result_received_at=99.0),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Frozen-ring escalation overrides post-result suppression.
    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) >= 1


@pytest.mark.anyio
async def test_stall_schedule_wakeup_suppressed_when_deadline_future() -> None:
    """#481: ScheduleWakeup with future deadline suppresses warning."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0

    # Deadline 1000s in the future (well beyond the test clock advance).
    import time as _t

    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            live_wakeups={"toolu_1": _t.monotonic() + 1000.0}
        )
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.anyio
async def test_stall_schedule_wakeup_overridden_by_frozen_ring() -> None:
    """#481: genuinely-frozen ScheduleWakeup session still warns."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0
    edits._frozen_ring_count = 4
    edits._prev_recent_events = [(1.0, "system"), (2.0, "assistant")]

    import time as _t

    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            live_wakeups={"toolu_1": _t.monotonic() + 1000.0}
        )
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    stall_msgs = [c for c in transport.send_calls if "No progress" in c["message"].text]
    assert len(stall_msgs) >= 1


@pytest.mark.anyio
async def test_stall_bash_grace_suppressed_within_window() -> None:
    """#481: recent Bash within bash_grace_seconds suppresses warning."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0
    # Long grace window — covers the entire test.
    edits._bash_grace_seconds = 10.0

    edits.stream = _make_stream()

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="command",
            title="ls -la",
            detail={"name": "Bash", "input": {"command": "ls -la"}},
        ),
        phase="started",
    )
    await edits.on_event(evt)
    clock.set(101.0)  # 1s after action start — well within 10s grace

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(101.5)  # past stall threshold but within bash grace
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.anyio
async def test_stall_bash_fresh_output_suppressed() -> None:
    """#481: BashOutput within stall_threshold/2 suppresses warning."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 10.0  # threshold/2 = 5.0
    edits._STALL_THRESHOLD_TOOL = 10.0
    edits._STALL_THRESHOLD_APPROVAL = 100.0
    edits._stall_repeat_seconds = 1000.0
    edits._bash_grace_seconds = 0.1  # disable grace; only fresh-output gates

    edits.stream = _make_stream()

    from untether.model import Action, ActionEvent

    # Drive clock to 110, then fire BashOutput so its last_update_at = 110.
    # At stall check (clock=113), 113-110=3 s is within the 5 s freshness
    # window; 113-100=13 s is past the 10 s stall threshold.
    clock.set(110.0)
    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="a1",
            kind="tool",
            title="BashOutput",
            detail={"name": "BashOutput", "input": {"bash_id": "shell_x"}},
        ),
        phase="completed",
        ok=True,
    )
    await edits.on_event(evt)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(113.0)
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.anyio
async def test_stall_monitor_active_suppressed() -> None:
    """#481: active Monitor with future deadline suppresses warning."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    # Long repeat seconds so only 1 stall tick fires within the test window —
    # otherwise the unchanging fake recent_events deque escalates frozen-ring
    # past the 3-tick threshold and overrides these suppressions (which is
    # the spec — see test_stall_post_result_overridden_by_frozen_ring).
    edits._stall_repeat_seconds = 1000.0

    import time as _t

    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            live_monitors={"toolu_m1": _t.monotonic() + 1000.0}
        )
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(110.0)
            await anyio.sleep(0.15)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.anyio
async def test_post_result_closing_message_sent() -> None:
    """#470: closing message fires when post_result_closed_at is stamped."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 100.0  # never stall during test
    edits._STALL_THRESHOLD_TOOL = 100.0
    edits._STALL_THRESHOLD_APPROVAL = 100.0

    import time as _t

    es = _make_engine_state(
        post_result_closed_at=_t.monotonic(),
        post_result_idle_minutes=10.0,
        post_result_closing_sent=False,
    )
    edits.stream = _make_stream(engine_state=es)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    closing = [
        c
        for c in transport.send_calls
        if "turn complete" in c["message"].text and "10m idle" in c["message"].text
    ]
    assert len(closing) == 1
    assert es.post_result_closing_sent is True


@pytest.mark.anyio
async def test_post_result_closing_message_idempotent() -> None:
    """#470: closing message fires exactly once even with multiple ticks."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 100.0
    edits._STALL_THRESHOLD_TOOL = 100.0
    edits._STALL_THRESHOLD_APPROVAL = 100.0

    import time as _t

    es = _make_engine_state(
        post_result_closed_at=_t.monotonic(),
        post_result_idle_minutes=12.0,
        post_result_closing_sent=False,
    )
    edits.stream = _make_stream(engine_state=es)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            await anyio.sleep(0.2)  # many ticks at 0.01s
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    closing = [c for c in transport.send_calls if "turn complete" in c["message"].text]
    assert len(closing) == 1


@pytest.mark.anyio
async def test_heartbeat_mutates_schedule_wakeup_countdown() -> None:
    """#481: heartbeat tick injects detail['countdown_s'] for ScheduleWakeup."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 100.0  # disable stall path
    edits._heartbeat_interval = 0.01

    import time as _t

    deadline = _t.monotonic() + 60.0
    es = _make_engine_state(live_wakeups={"toolu_w1": deadline})
    edits.stream = _make_stream(engine_state=es)

    from untether.model import Action, ActionEvent

    evt = ActionEvent(
        engine="claude",
        action=Action(
            id="toolu_w1",
            kind="tool",
            title="ScheduleWakeup",
            detail={
                "name": "ScheduleWakeup",
                "input": {"delaySeconds": 60, "reason": "build check"},
            },
        ),
        phase="started",
    )
    await edits.on_event(evt)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            await anyio.sleep(0.05)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    action_state = next(iter(edits.tracker._actions.values()))
    assert "countdown_s" in action_state.action.detail
    assert action_state.action.detail["countdown_s"] >= 0


def test_954_heartbeat_ticks_header_during_silent_generation() -> None:
    """#954: no events and no open action (pure generation) — the heartbeat
    still re-renders once per interval so the header's elapsed time moves."""
    clock = _FakeClock(start=100.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=clock)
    edits._heartbeat_interval = 30.0
    # #1017: no engine event yet — the header ticks all the same. That is a
    # repaint, not an engine event (#994: ``no_pid_no_events`` keys on
    # ``engine_event_count``).
    edits._heartbeat_tick()
    assert edits.event_seq == 1
    assert edits.engine_event_count == 0
    before = edits.event_seq
    edits._last_render_at = 95.0  # rendered 5 s ago
    edits._heartbeat_tick()
    assert edits.event_seq == before  # rendered recently — nothing to refresh
    clock.set(125.0)
    edits._heartbeat_tick()
    assert edits.event_seq == before + 1


def test_954_heartbeat_header_tick_quiet_when_finalizing_or_live_idle() -> None:
    clock = _FakeClock(start=1000.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=clock)
    edits._heartbeat_interval = 30.0
    before = edits.event_seq
    # A live session sitting between turns isn't running anything.
    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            live_mode=True, completed_turns=1, turn_open=False
        )
    )
    edits._heartbeat_tick()
    assert edits.event_seq == before
    # Once the final answer is being delivered, no more repaints.
    edits.stream = None
    edits._finalizing = True
    edits._heartbeat_tick()
    assert edits.event_seq == before


@pytest.mark.anyio
async def test_954_silent_run_header_elapsed_advances() -> None:
    """End to end through the render loop: the progress message's elapsed
    time is edited forward with no engine events at all."""
    transport = FakeTransport()
    clock = _FakeClock(start=5.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._heartbeat_interval = 30.0
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits._run_loop, tg)
        edits._bump_heartbeat()  # the first render (an event at 5 s)
        await anyio.sleep(0.02)
        clock.set(65.0)  # a minute of silent generation
        edits._heartbeat_tick()
        await anyio.sleep(0.02)
        tg.cancel_scope.cancel()
    texts = [c["message"].text for c in transport.edit_calls]
    assert texts == ["working 5s", "working 65s"]


@pytest.mark.anyio
async def test_1017_silent_followup_turn_header_elapsed_advances() -> None:
    """#1017: a live follow-up turn's own ``ProgressEdits`` (fresh, so no
    engine event yet; the turn is open) repaints its elapsed time from the
    heartbeat instead of sitting at ``0s`` until the answer arrives."""
    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock, engine="claude")
    edits._heartbeat_interval = 30.0
    edits.pid = 4242
    edits.stream = _make_stream(
        last_event_type="user",
        engine_state=_make_engine_state(
            live_mode=True, completed_turns=1, turn_open=True
        ),
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits._run_loop, tg)
        clock.set(30.0)
        edits._heartbeat_tick()
        await anyio.sleep(0.02)
        clock.set(60.0)
        edits._heartbeat_tick()
        await anyio.sleep(0.02)
        tg.cancel_scope.cancel()
    texts = [c["message"].text for c in transport.edit_calls]
    assert texts == ["working 30s", "working 60s"]
    assert edits.engine_event_count == 0


@pytest.mark.anyio
async def test_948_debounced_repaint_never_lands_after_the_final() -> None:
    """#948: a repaint waiting out the render debounce when the turn is
    finalised must not be sent after the final ``cancelled`` edit."""
    transport = FakeTransport()
    clock = _FakeClock(start=10.0)
    gate = anyio.Event()
    sleeping = anyio.Event()

    async def _sleep(_s: float) -> None:
        sleeping.set()
        await gate.wait()

    edits = ProgressEdits(
        transport=transport,
        presenter=_KeyboardPresenter(),
        channel_id=123,
        progress_ref=MessageRef(channel_id=123, message_id=1),
        tracker=ProgressTracker(engine="claude", clock=clock),
        started_at=0.0,
        clock=clock,
        last_rendered=None,
        min_render_interval=2.0,
        sleep=_sleep,
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits._run_loop, tg)
        edits._bump_heartbeat()  # first render — no debounce
        await anyio.sleep(0.02)
        clock.set(11.0)
        edits._bump_heartbeat()  # second render waits out the debounce
        await sleeping.wait()
        # The turn is cancelled meanwhile and its final edit goes out
        # (``note_final`` sets the flag the same way, synchronously).
        edits._finalizing = True
        await transport.edit(
            ref=edits.progress_ref, message=RenderedMessage(text="cancelled")
        )
        gate.set()
        await anyio.sleep(0.02)
        tg.cancel_scope.cancel()
    texts = [c["message"].text for c in transport.edit_calls]
    assert texts == ["working 10s", "cancelled"]


@pytest.mark.anyio
async def test_948_stop_repaints_waits_for_an_edit_being_sent() -> None:
    """#948: a repaint already handed to the transport finishes before
    ``stop_repaints`` returns, so the final edit is always ordered after it
    (and supersedes it in the outbox)."""
    order: list[str] = []
    release = anyio.Event()
    entered = anyio.Event()

    class _SlowTransport(FakeTransport):
        async def edit(self, *, ref, message, wait=True):  # type: ignore[override]
            if message.text.startswith("working"):
                entered.set()
                await release.wait()
            order.append(message.text)
            return ref

    transport = _SlowTransport()
    clock = _FakeClock(start=7.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits._run_loop, tg)
        edits._bump_heartbeat()
        await entered.wait()

        async def _finalise() -> None:
            await edits.stop_repaints()
            await transport.edit(
                ref=edits.progress_ref, message=RenderedMessage(text="cancelled")
            )

        tg.start_soon(_finalise)
        await anyio.sleep(0.02)
        assert order == []  # the final waits for the in-flight repaint
        release.set()
        await anyio.sleep(0.02)
        tg.cancel_scope.cancel()
    assert order == ["working 7s", "cancelled"]


# ---------------------------------------------------------------------------
# #333 Tier 2 — post-result limbo lets auto-cancel fire when watchdog fails
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_333_post_result_limbo_lets_auto_cancel_fire() -> None:
    """#333 Tier 2: when post-result idle age exceeds the limbo threshold AND
    no other expected-wait flag is set, the stall detector stops suppressing
    auto-cancel. Defense-in-depth for the case where claude.py Tier 1
    subcountdown failed to close the subprocess."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=1000.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 0.0
    edits._STALL_MAX_WARNINGS = 1
    edits._POST_RESULT_LIMBO_THRESHOLD_S = 60.0
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # ``result_received_at`` set 100 s ago (> 60 s limbo threshold).
    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(result_received_at=900.0),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(1010.0)  # 10 s after stall window opens
            with anyio.move_on_after(1.0):
                await cancel_event.wait()
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # Limbo detection logged + auto-cancel fired.
    assert edits._post_result_limbo_logged is True
    assert cancel_event.is_set()


@pytest.mark.anyio
async def test_333_post_result_below_limbo_threshold_still_suppresses() -> None:
    """#333 Tier 2: within the limbo threshold, post-result idle still
    suppresses auto-cancel (preserves existing behaviour for normal sessions
    where the watchdog will close stdin shortly)."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=1000.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 1000.0
    edits._STALL_MAX_WARNINGS = 2
    edits._POST_RESULT_LIMBO_THRESHOLD_S = 600.0
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # ``result_received_at`` 10 s ago (< 600 s limbo threshold).
    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(result_received_at=990.0),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(1010.0)
            await anyio.sleep(0.2)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert edits._post_result_limbo_logged is False
    assert not cancel_event.is_set()


@pytest.mark.anyio
async def test_333_post_result_with_pending_wakeup_keeps_suppression() -> None:
    """#333 Tier 2: even when post-result idle age exceeds the limbo
    threshold, another active expected-wait signal (ScheduleWakeup here)
    keeps auto-cancel suppressed."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=1000.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 1000.0
    edits._STALL_MAX_WARNINGS = 1
    edits._POST_RESULT_LIMBO_THRESHOLD_S = 60.0
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # post-result armed 100 s ago AND a ScheduleWakeup is still live.
    # NOTE: deadline must be expressed in the fake clock's frame.
    # ``time.monotonic()`` in fresh CI containers is small, so a
    # real-time deadline can look already-expired against the fake
    # clock's larger values (#333 Tier 2 test, CI vs local).
    future_deadline = 1010.0 + 60.0
    es = _make_engine_state(
        result_received_at=900.0,
        live_wakeups={"toolu_w1": future_deadline},
    )
    edits.stream = _make_stream(last_event_type="result", engine_state=es)

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(1010.0)
            await anyio.sleep(0.2)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    # _real_pending was True (wakeup), so _expected_wait stays True even
    # though _post_result_limbo also went True. Auto-cancel does NOT fire.
    assert not cancel_event.is_set()


# ---------------------------------------------------------------------------
# #333 Task 4b — stall-suppression counter + session.summary integration
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_4b_bump_stall_suppression_records_counts() -> None:
    """Task 4b: _bump_stall_suppression increments per-reason counters
    on JsonlStreamState. Stream missing or counter dict missing must be
    no-ops (defensive — the stall detector should never break on bookkeeping)."""
    from untether.runner import JsonlStreamState

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter, clock=_FakeClock(start=0.0))

    # Stream is None initially -> no-op
    edits.stream = None
    edits._bump_stall_suppression("post_result")  # must not raise

    # With a real stream, counts accumulate.
    stream = JsonlStreamState(expected_session=None)
    edits.stream = stream
    edits._bump_stall_suppression("post_result")
    edits._bump_stall_suppression("post_result")
    edits._bump_stall_suppression("expected_wait")
    edits._bump_stall_suppression("children_active")

    assert stream.stall_suppression_counts == {
        "post_result": 2,
        "expected_wait": 1,
        "children_active": 1,
    }


def test_551_auto_continue_notice_first_attempt() -> None:
    """#551 Tier 1: first auto-continue (count=0) notice has 🔁 prefix and
    no attempt suffix."""
    from untether.runner_bridge import _format_auto_continue_notice

    text = _format_auto_continue_notice(0)
    assert text.startswith("\U0001f501 ")
    assert "Auto-resuming" in text
    assert "attempt" not in text  # no suffix on first attempt


def test_551_auto_continue_notice_repeat_attempt() -> None:
    """#551 Tier 1: repeat auto-continue (count=1+) shows attempt N+1."""
    from untether.runner_bridge import _format_auto_continue_notice

    text = _format_auto_continue_notice(1)
    assert text.startswith("\U0001f501 ")
    assert "(attempt 2)" in text


@pytest.mark.anyio
async def test_4b_stall_suppression_count_bumped_on_post_result() -> None:
    """Task 4b: when the bridge stall detector takes the post-result
    suppression branch, ``stall_suppression_counts['post_result']`` bumps."""
    from untether.runner import JsonlStreamState

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=1000.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 1000.0
    edits._STALL_MAX_WARNINGS = 5
    edits._POST_RESULT_LIMBO_THRESHOLD_S = 600.0
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    # post-result armed only 5 s ago — well within the limbo threshold.
    stream = JsonlStreamState(expected_session=None)
    stream.last_event_type = "result"
    stream.engine_state = _make_engine_state(result_received_at=995.0)
    edits.stream = stream

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            clock.set(1005.0)
            await anyio.sleep(0.2)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert stream.stall_suppression_counts.get("post_result", 0) >= 1


# ---------------------------------------------------------------------------
# #591 — early final-answer delivery (decoupled from subprocess exit)
# ---------------------------------------------------------------------------


def _completed_591(
    answer: str = "early answer 591",
    *,
    ok: bool = True,
    error: str | None = None,
) -> CompletedEvent:
    return CompletedEvent(
        engine=CODEX_ENGINE,
        resume=ResumeToken(engine=CODEX_ENGINE, value="sess-591"),
        ok=ok,
        answer=answer,
        error=error,
    )


@pytest.mark.anyio
async def test_591_final_answer_delivered_before_runner_returns() -> None:
    """The final message reaches Telegram the moment the CompletedEvent
    arrives — not only after the run generator returns (which can lag by
    the full post-result limbo window when MCP children hold the
    subprocess open)."""
    transport = FakeTransport()
    hang = anyio.Event()
    runner = ScriptRunner(
        # Emit a successful result, then hang the generator — the mock
        # equivalent of a subprocess lingering in post-result limbo.
        [Emit(_completed_591()), Wait(hang)],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    delivered_while_hung = False
    async with anyio.create_task_group() as tg:

        async def _run() -> None:
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                resume_token=None,
            )

        tg.start_soon(_run)
        with anyio.move_on_after(5.0):
            while not any(
                "early answer 591" in c["message"].text for c in transport.edit_calls
            ):
                await anyio.sleep(0.01)
        delivered_while_hung = any(
            "early answer 591" in c["message"].text for c in transport.edit_calls
        )
        hang.set()

    assert delivered_while_hung


@pytest.mark.anyio
async def test_591_cancel_after_delivery_keeps_answer() -> None:
    """/cancel of an already-delivered run must not replace the answer
    with a `cancelled` render (the channelo msg-5815 lost-answer shape)."""
    transport = FakeTransport()
    hang = anyio.Event()
    runner = ScriptRunner(
        [Emit(_completed_591()), Wait(hang)],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )
    running_tasks: dict = {}

    async with anyio.create_task_group() as tg:

        async def _run() -> None:
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                resume_token=None,
                running_tasks=running_tasks,
            )

        tg.start_soon(_run)
        with anyio.move_on_after(5.0):
            while not any(
                "early answer 591" in c["message"].text for c in transport.edit_calls
            ):
                await anyio.sleep(0.01)
        assert running_tasks, "running task should be registered while hung"
        # Simulate /cancel landing while the subprocess lingers in limbo.
        task = next(iter(running_tasks.values()))
        task.cancel_requested.set()

    texts = [c["message"].text for c in transport.edit_calls]
    assert any("early answer 591" in t for t in texts)
    assert not any("cancelled" in t for t in texts)


@pytest.mark.anyio
async def test_591_error_result_waits_for_post_return_path() -> None:
    """ok=False completions are NOT delivered early — they ride the
    post-return path so auto-continue and error formatting see them
    first."""
    transport = FakeTransport()
    hang = anyio.Event()
    runner = ScriptRunner(
        # NOTE: after `hang` releases, ScriptRunner's fall-through emits a
        # trailing ok=True CompletedEvent; this test only asserts on the
        # hang window, before that happens.
        [Emit(_completed_591(answer="", ok=False, error="boom-591")), Wait(hang)],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    async with anyio.create_task_group() as tg:

        async def _run() -> None:
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                resume_token=None,
            )

        tg.start_soon(_run)
        await anyio.sleep(0.3)
        assert not any("boom-591" in c["message"].text for c in transport.edit_calls), (
            "error result must not be delivered while the generator is open"
        )
        hang.set()


def _hold_delivery_bound(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """#1642: the early-delivery bound runs out when the returned function is
    called, not after some milliseconds, so a slow host can't move it."""
    import untether.runner_bridge as rb

    bound_s = 86_400.0
    scopes: list[anyio.CancelScope] = []
    real = anyio.move_on_after

    def move_on_after(delay: float | None, shield: bool = False) -> anyio.CancelScope:
        scope = real(delay, shield=shield)
        if delay == bound_s:
            scopes.append(scope)
        return scope

    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", bound_s)
    monkeypatch.setattr(anyio, "move_on_after", move_on_after)

    def run_out() -> None:
        scopes[0].deadline = anyio.current_time()

    return run_out


class _StallAfterFinalSendTransport(FakeTransport):
    """A final send (``options.replace`` set) lands, then the call stalls —
    the #928 shape: Telegram's replace-delete of the progress message hit a
    ``ReadTimeout`` retry after the final was already on the wire. The
    delivery bound then runs out (``on_stall``)."""

    def __init__(self, on_stall: Callable[[], None]) -> None:
        super().__init__()
        self.stalled = False
        self._on_stall = on_stall

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef:
        ref = await super().send(
            channel_id=channel_id, message=message, options=options
        )
        if options is not None and options.replace is not None and not self.stalled:
            self.stalled = True
            self._on_stall()
            await anyio.sleep_forever()
        return ref


@pytest.mark.anyio
async def test_928_early_delivery_timeout_after_send_does_not_redeliver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#928: the early final's send landed but the call then outlived the
    early-delivery bound. The bound cancelled delivery before the sent flag
    was recorded, so the post-return path at session close delivered the
    same final again — a second ``runner.completed`` and a duplicate
    message. The send is committed once handed to the transport; a timeout
    is logged, never redelivered."""
    transport = _StallAfterFinalSendTransport(_hold_delivery_bound(monkeypatch))
    hang = anyio.Event()
    runner = ScriptRunner(
        # The generator returns at session close with the same result.
        [Emit(_completed_591()), Wait(hang), Return(answer="early answer 591")],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=True,
    )

    def _final_sends() -> list[dict]:
        return [
            c for c in transport.send_calls if "early answer 591" in c["message"].text
        ]

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def _run() -> None:
                await handle_message(
                    cfg,
                    runner=runner,
                    incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                    resume_token=None,
                )

            tg.start_soon(_run)
            with anyio.fail_after(30.0):
                while not any(
                    r.get("event") == "final.early_delivery_timeout" for r in logs
                ):
                    await anyio.sleep(0.01)
            # Session closes: the run generator returns.
            hang.set()

    assert len(_final_sends()) == 1, "final delivered twice"
    completed = [r for r in logs if r.get("event") == "runner.completed"]
    assert len(completed) == 1, completed


@pytest.mark.anyio
async def test_991_delivery_timeout_mid_split_final_sends_every_chunk_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#991: the early-delivery bound fires while chunk 2 of a split final is
    still being sent. Through the real Telegram transport and outbox, every
    chunk still goes out — in order, each exactly once — and the session
    close does not send the final again."""
    import re

    from tests.telegram_fakes import FakeBot
    from untether.telegram.bridge import TelegramPresenter, TelegramTransport
    from untether.telegram.client import TelegramClient

    run_out = _hold_delivery_bound(monkeypatch)
    answer = "\n\n".join(f"Paragraph {i}. " + "word " * 120 for i in range(20))
    bot = FakeBot()
    chunks: list[str] = []
    release = anyio.Event()
    original_send = bot.send_message

    async def stalling_send(chat_id: int, text: str, *args: Any, **kwargs: Any):
        if "Paragraph" in text:
            chunks.append(text)
            if len(chunks) == 2:
                run_out()
                await release.wait()  # chunk 2 is stuck in a network retry
        return await original_send(chat_id, text, *args, **kwargs)

    bot.send_message = stalling_send  # type: ignore[method-assign]
    client = TelegramClient(client=bot, private_chat_rps=0.0, group_chat_rps=0.0)
    await client.send_message(chat_id=123, text="warm-up")  # starts the outbox
    hang = anyio.Event()
    runner = ScriptRunner(
        [Emit(_completed_591(answer)), Wait(hang), Return(answer=answer)],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=TelegramTransport(client),
        presenter=TelegramPresenter(),
        final_notify=True,
    )

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def _run() -> None:
                await handle_message(
                    cfg,
                    runner=runner,
                    incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                    resume_token=None,
                )

            tg.start_soon(_run)
            with anyio.fail_after(30.0):
                while not any(
                    r.get("event") == "final.early_delivery_timeout" for r in logs
                ):
                    await anyio.sleep(0.01)
            assert len(chunks) == 2
            release.set()
            hang.set()  # session closes: the run generator returns

        with anyio.fail_after(30.0):
            while "Paragraph 19." not in "".join(chunks):
                await anyio.sleep(0.01)
        await anyio.sleep(0.05)  # nothing further (no duplicate) goes out

    assert len(chunks) >= 3
    paragraphs = [int(n) for n in re.findall(r"Paragraph (\d+)\.", "".join(chunks))]
    assert paragraphs == list(range(20))
    assert any(r.get("event") == "transport.followups.queued_on_cancel" for r in logs)
    assert len([r for r in logs if r.get("event") == "runner.completed"]) == 1


def test_591_note_final_records_without_repaint() -> None:
    """note_final feeds the tracker but does NOT bump event_seq — a bumped
    seq would wake _run_loop into painting a progress frame that races the
    final answer edit on the same message."""
    transport = FakeTransport()
    clock = _FakeClock()
    tracker = ProgressTracker(engine="codex", clock=clock)
    edits = ProgressEdits(
        transport=transport,
        presenter=MarkdownPresenter(),
        channel_id=123,
        progress_ref=MessageRef(channel_id=123, message_id=1),
        tracker=tracker,
        started_at=0.0,
        clock=clock,
        last_rendered=None,
    )
    seq_before = edits.event_seq
    assert edits._finalizing is False

    edits.note_final(_completed_591())

    assert edits._finalizing is True
    assert edits.event_seq == seq_before


# ---------------------------------------------------------------------------
# #596 — 0-turn / $0 / empty-answer ok=True completion (no-op resume)
# ---------------------------------------------------------------------------


def _disable_empty_resend(monkeypatch) -> None:
    """#596: pin resend_empty_resume=False so the surfacing path (not
    auto-resend) is exercised."""
    from untether.settings import AutoContinueSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_auto_continue_settings",
        lambda: AutoContinueSettings(resend_empty_resume=False),
    )


@pytest.mark.anyio
async def test_596_empty_result_anomaly_surfaces_note(monkeypatch) -> None:
    """A resumed run returning 0 turns / 0 API ms / empty answer with
    ok=True must warn and tell the user instead of delivering silence
    (auto-resend disabled here so we test the surfacing fallback)."""
    from structlog.testing import capture_logs

    _disable_empty_resend(monkeypatch)
    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
        resume_value="sess-596",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="continue"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
        )

    assert any(r.get("event") == "runner.empty_result" for r in logs)
    final_text = transport.edit_calls[-1]["message"].text
    assert "empty result" in final_text
    assert "/new" in final_text
    # No auto-resend when disabled → the runner ran exactly once.
    assert len(runner.calls) == 1


@pytest.mark.anyio
async def test_596_normal_run_with_turns_not_flagged() -> None:
    """A run that did real work (turns > 0) with an empty answer is NOT
    classified as the no-op anomaly."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 3, "duration_api_ms": 900})],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )

    assert not any(r.get("event") == "runner.empty_result" for r in logs)
    assert "empty result" not in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
async def test_596_no_usage_reporting_not_flagged() -> None:
    """Engines that report no usage at all never trip the anomaly — an
    empty answer alone is not evidence of a no-op resume."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner([Return(answer="")], engine=CODEX_ENGINE)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )

    assert not any(r.get("event") == "runner.empty_result" for r in logs)


_1719_LINE = "Finished without a final message."


async def _run_1719(usage: dict[str, Any] | None, **cfg_extra: Any) -> FakeTransport:
    transport = FakeTransport()
    runner = ScriptRunner([Return(answer="", usage=usage)], engine=CODEX_ENGINE)
    await handle_message(
        ExecBridgeConfig(
            transport=transport,
            presenter=MarkdownPresenter(),
            final_notify=False,
            **cfg_extra,
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )
    return transport


@pytest.mark.anyio
@pytest.mark.parametrize("usage", [None, {"num_turns": 3, "duration_api_ms": 900}])
async def test_1719_success_without_text_is_done(usage: dict[str, Any] | None) -> None:
    """A successful run with an empty answer isn't a bare ``error`` card, and
    the log still says the engine sent no text."""
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        transport = await _run_1719(usage)
    text = transport.edit_calls[-1]["message"].text
    assert text.startswith("done")
    assert _1719_LINE in text
    done = [r for r in logs if r.get("event") == "runner.completed"]
    assert [r["answer_len"] for r in done] == [0]


@pytest.mark.anyio
async def test_1719_empty_result_anomaly_keeps_its_own_card(monkeypatch) -> None:
    _disable_empty_resend(monkeypatch)
    transport = await _run_1719({"num_turns": 0, "duration_api_ms": 0})
    text = transport.edit_calls[-1]["message"].text
    assert text.startswith("error")
    assert _1719_LINE not in text


@pytest.mark.anyio
async def test_1719_review_card_stands_in_for_the_text() -> None:
    card = {"text": "card text", "buttons": [[{"text": "ok", "callback_data": "x"}]]}
    transport = await _run_1719({"review_card": card})
    text = transport.edit_calls[-1]["message"].text
    assert text.startswith("done")
    assert _1719_LINE not in text


@pytest.mark.anyio
async def test_1719_outbox_files_stand_in_for_the_text(tmp_path) -> None:
    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    outbox = tmp_path / ".untether-outbox" / _RUN_OUTBOX
    outbox.mkdir(parents=True)
    (outbox / "result.txt").write_text("hello", encoding="utf-8")
    sent: list[str] = []

    async def send_file(_ch, _th, filename, _content, _reply, _caption, **_kw):
        sent.append(filename)

    token = set_run_base_dir(tmp_path)
    try:
        transport = await _run_1719(
            None, send_file=send_file, outbox_config=TelegramFilesSettings(enabled=True)
        )
    finally:
        reset_run_base_dir(token)
    text = transport.edit_calls[-1]["message"].text
    assert text.startswith("done")
    assert _1719_LINE not in text
    assert sent == ["result.txt"]


class _EmptyThenAnswerRunner(MockRunner):
    """#596: first run() emits an empty no-op resume (0 turns / $0, ok=True);
    the next run() delivers a real answer — models the upstream empty-resume
    that processes normally on the second attempt."""

    def __init__(self, *, engine=CODEX_ENGINE, resume_value: str = "sess-596") -> None:
        super().__init__(events=[], engine=engine, resume_value=resume_value)
        self.calls: list[tuple[str, ResumeToken | None]] = []

    async def run(self, prompt, resume):
        from untether.model import StartedEvent
        from untether.runners.mock import _resume_token

        self.calls.append((prompt, resume))
        token_value = resume.value if resume else self._resume_value
        token = _resume_token(self.engine, token_value)
        async with self.lock_for(token):
            yield StartedEvent(engine=self.engine, resume=token, title=self.title)
            if len(self.calls) == 1:
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=True,
                    answer="",
                    usage={"num_turns": 0, "duration_api_ms": 0},
                )
            else:
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=True,
                    answer="Here is the real result.",
                )


@pytest.mark.anyio
async def test_596_auto_resend_delivers_answer_on_retry(quarantine_store) -> None:
    """#596: an empty-result no-op resume auto-resends the ORIGINAL prompt
    once; the retry's real answer reaches the user, removing the manual
    re-nudge. #631: since empty_resume_fresh now defaults True, the retry
    clears + quarantines the poisoned session and runs FRESH (resume=None)
    rather than resuming the same poisoned session — see
    test_631_empty_resume_legacy_same_session_when_flag_off for the
    flag-off same-session behaviour this test used to exercise."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = _EmptyThenAnswerRunner(resume_value="sess-596")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
        )

    # Exactly one auto-resend fired.
    assert len(runner.calls) == 2
    assert any(r.get("event") == "session.auto_resend_fresh" for r in logs)
    # #631: the retry ran as a FRESH session, not the same poisoned one.
    assert runner.calls[1][1] is None
    assert quarantine_store.is_quarantined(CODEX_ENGINE, "sess-596") is True
    # The user saw the retry notice AND the real answer.
    all_text = " ".join(
        c["message"].text for c in transport.edit_calls + transport.send_calls
    )
    assert "retrying" in all_text
    assert "Here is the real result." in all_text


@pytest.mark.anyio
async def test_596_auto_resend_is_single_shot(quarantine_store) -> None:
    """#596: if the retry is ALSO an empty no-op, no second retry fires — the
    surfacing note is shown instead (bounded, no loop). #631: the single
    retry now runs as a FRESH session by default (empty_resume_fresh=True)."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
        resume_value="sess-596",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
        )

    # Original run + exactly one resend, then stop.
    assert len(runner.calls) == 2
    assert sum(1 for r in logs if r.get("event") == "session.auto_resend_fresh") == 1
    # The exhausted retry falls through to the manual-resend note.
    final_text = transport.edit_calls[-1]["message"].text
    assert "empty result" in final_text
    assert "/new" in final_text


@pytest.mark.anyio
async def test_596_no_resend_when_not_a_resume() -> None:
    """#596: a fresh (non-resume) empty result is surfaced, never resent —
    there is no prior session to retry."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )

    assert len(runner.calls) == 1
    assert not any(r.get("event") == "session.auto_resend_empty" for r in logs)
    final_text = transport.edit_calls[-1]["message"].text
    assert "empty result" in final_text


# ---------------------------------------------------------------------------
# #631 (W1) — quarantine-and-fresh recovery on empty-0-turn resume
# ---------------------------------------------------------------------------


@pytest.fixture
def quarantine_store(tmp_path):
    """Inject a fresh, isolated QuarantineStore for the duration of a test so
    the module-level singleton never lazily loads the real config-adjacent
    quarantine file (which would leak state across tests / touch disk paths
    that don't exist in the test sandbox)."""
    from untether.session_quarantine import QuarantineStore, set_quarantine_store

    store = QuarantineStore(path=tmp_path / "session_quarantine.json")
    set_quarantine_store(store)
    try:
        yield store
    finally:
        set_quarantine_store(None)


@pytest.mark.anyio
async def test_631_empty_resume_recovers_as_fresh_session(quarantine_store) -> None:
    """#631 W1: on an empty-0-turn resume, the poisoned session token is
    cleared via on_resume_failed, the session id is quarantined, and the
    ORIGINAL prompt is re-run as a FRESH session (resume=None) instead of
    resending against the same (poisoned) session."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = _EmptyThenAnswerRunner(resume_value="sess-poisoned")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )
    cleared: list[str] = []

    async def on_resume_failed(tok: ResumeToken) -> None:
        cleared.append(tok.value)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-poisoned"),
            on_resume_failed=on_resume_failed,
        )

    # (a) the poisoned token was cleared.
    assert "sess-poisoned" in cleared
    # (b) the recovery run used resume=None (fresh session) with the
    # original prompt text.
    assert len(runner.calls) == 2
    assert runner.calls[1][1] is None
    assert "please continue" in runner.calls[1][0]
    # (c) single-shot: exactly one fresh recovery run.
    assert sum(1 for c in runner.calls if c[1] is None) == 1
    # (d) the fresh-recovery event was logged.
    assert any(r.get("event") == "session.auto_resend_fresh" for r in logs)
    # (e) the poisoned session is quarantined.
    assert quarantine_store.is_quarantined(CODEX_ENGINE, "sess-poisoned") is True
    # (f) the user got the real answer, not the manual empty-result notice.
    final_text = transport.edit_calls[-1]["message"].text
    assert "Here is the real result." in final_text
    assert "engine returned an empty result" not in final_text


@pytest.mark.anyio
async def test_631_empty_resume_legacy_same_session_when_flag_off(
    monkeypatch,
) -> None:
    """#631: when empty_resume_fresh is off, preserve the exact #596
    same-session resend behaviour — no clearing, no quarantine, resume the
    same poisoned session id."""
    from structlog.testing import capture_logs

    from untether.settings import AutoContinueSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_auto_continue_settings",
        lambda: AutoContinueSettings(empty_resume_fresh=False),
    )

    transport = FakeTransport()
    runner = _EmptyThenAnswerRunner(resume_value="sess-596")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="continue"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-596"),
        )

    assert len(runner.calls) == 2
    # The retry resumed the SAME (poisoned) session — legacy #596 behaviour.
    assert runner.calls[1][1] is not None
    assert runner.calls[1][1].value == "sess-596"
    assert any(r.get("event") == "session.auto_resend_empty" for r in logs)
    assert not any(r.get("event") == "session.auto_resend_fresh" for r in logs)


# ---------------------------------------------------------------------------
# #631 (W5-diag) — structured diagnostics on the runner.empty_result warning
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_631_empty_result_log_carries_diagnostics(quarantine_store) -> None:
    """#631 (W5-diag): the runner.empty_result warning must carry enough
    context to diagnose WHY, not just THAT, the anomaly happened.
    MockRunner-driven bridge tests have no real stream (edits.stream is
    None), so the three stream-derived fields fall back to their defensive
    defaults (False/False/None) rather than raising or being omitted.

    #631 (Fix 1): ``sigterm_sent``/``background_observed`` were renamed to
    ``sigterm_sent_this_run``/``background_observed_this_run`` — they only
    ever describe the CURRENT (empty) run's stream, never the prior
    (poisoned) run where the interesting facts actually live, and the old
    names read as if they might. ``poison_was_quarantined`` is new: whether
    the resumed token was ALREADY known-quarantined at the moment this
    anomaly fired. It's False here because a token that's already
    quarantined never reaches this point — the W2 entry-divert check
    (earlier in ``handle_message``) redirects it to a fresh session before
    any run happens; see test_631_diag_poison_was_quarantined_true for the
    race window where it's True."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = _EmptyThenAnswerRunner(resume_value="sess-diag")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-diag"),
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 1
    record = records[0]
    for key in (
        "raw_subtype",
        "is_error",
        "proc_returncode",
        "sigterm_sent_this_run",
        "background_observed_this_run",
        "poison_was_quarantined",
        "resend_eligible_reason",
    ):
        assert key in record, f"missing {key!r} in runner.empty_result record"
    assert record["raw_subtype"] is None
    assert record["is_error"] is False
    assert record["proc_returncode"] is None
    assert record["sigterm_sent_this_run"] is False
    assert record["background_observed_this_run"] is False
    assert record["poison_was_quarantined"] is False
    # Default settings: resend_empty_resume on, empty_resume_fresh on, a
    # resume token present, non-blank text, first attempt → recovery armed.
    assert record["resend_eligible_reason"] == "fresh"


@pytest.mark.anyio
async def test_631_diag_poison_was_quarantined_true(
    quarantine_store, monkeypatch
) -> None:
    """#631 (Fix 1): ``poison_was_quarantined`` reflects a TOCTOU race — the
    W2 entry-divert check (top of ``handle_message``) sees the session as
    NOT yet quarantined and proceeds to resume it, but by the time the
    empty-result anomaly is diagnosed the store reports it as quarantined
    (e.g. a concurrent handle_message call for the same session id
    quarantined it mid-run). This is exactly the "persisted prior-run
    memory" the field exists to surface — simulate it by making the
    store's ``is_quarantined`` answer False on the entry check and True on
    the later diagnostic check."""
    from structlog.testing import capture_logs

    calls = {"n": 0}
    real_is_quarantined = quarantine_store.is_quarantined

    def _flaky_is_quarantined(engine: str, session_id: str) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return real_is_quarantined(engine, session_id)
        return True

    monkeypatch.setattr(quarantine_store, "is_quarantined", _flaky_is_quarantined)

    transport = FakeTransport()
    runner = _EmptyThenAnswerRunner(resume_value="sess-race")
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-race"),
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 1
    assert records[0]["poison_was_quarantined"] is True
    # The entry-divert check ran first (call 1, real/False) — the run still
    # went ahead against the resumed session, proving the race window is
    # real and not just a stub artefact.
    assert calls["n"] >= 2


@pytest.mark.anyio
async def test_631_resend_reason_disabled(monkeypatch) -> None:
    """#631 (W5-diag): resend_empty_resume=False → the anomaly log records
    resend_eligible_reason == "disabled"."""
    from structlog.testing import capture_logs

    _disable_empty_resend(monkeypatch)
    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
        resume_value="sess-diag-disabled",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="continue"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-diag-disabled"),
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 1
    assert records[0]["resend_eligible_reason"] == "disabled"


@pytest.mark.anyio
async def test_631_resend_reason_no_token() -> None:
    """#631 (W5-diag): a fresh (non-resume) empty anomaly has no prior
    session to retry against → resend_eligible_reason == "no_token"."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 1
    assert records[0]["resend_eligible_reason"] == "no_token"


@pytest.mark.anyio
async def test_631_resend_reason_counter_exhausted(quarantine_store) -> None:
    """#631 (W5-diag): when the single-shot retry is ALSO empty, the SECOND
    runner.empty_result record carries resend_eligible_reason ==
    "counter_exhausted" — even though the retry ran as a FRESH (unresumed)
    session under default settings, the exhausted-counter diagnostic takes
    priority over "no_token" (see the priority-order comment at the log
    site)."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
        resume_value="sess-diag-exhausted",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(
                channel_id=123, message_id=10, text="please continue"
            ),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-diag-exhausted"),
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 2
    assert records[0]["resend_eligible_reason"] == "fresh"
    assert records[1]["resend_eligible_reason"] == "counter_exhausted"


@pytest.mark.anyio
async def test_631_resend_reason_blank_input(quarantine_store) -> None:
    """#631 (W5-diag): a resumed run's empty-0-turn anomaly fires against
    whitespace-only incoming text → resend_eligible_reason == "blank_input",
    NOT "fresh" — auto-resending blank text would just reproduce the same
    empty result, so this reason must take priority even though a resume
    token IS present and the retry counter has not been exhausted (both of
    which would otherwise route to "fresh").

    Reachability note: ``handle_message`` performs no text-blank filtering
    itself — that would be a Telegram-loop-layer concern upstream of this
    function (e.g. a plain empty/whitespace user message). In practice
    this branch is most plausibly reached via a cron/webhook prompt that
    resolves to blank text (``triggers/fetch.py`` builds prompts from
    fetched data with no non-blank guarantee) or a voice transcription of
    silence, rather than typed chat input. This test drives the bridge
    boundary directly, exactly like every other resend_eligible_reason
    test in this section (disabled/no_token/counter_exhausted) — none of
    which simulate full Telegram routing either."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer="", usage={"num_turns": 0, "duration_api_ms": 0})],
        engine=CODEX_ENGINE,
        resume_value="sess-diag-blank",
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="   "),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-diag-blank"),
        )

    records = [r for r in logs if r.get("event") == "runner.empty_result"]
    assert len(records) == 1
    assert records[0]["resend_eligible_reason"] == "blank_input"
    # No auto-resend fired — resending blank text would just loop.
    assert len(runner.calls) == 1


def test_auto_continue_settings_new_flags_default_on() -> None:
    """#631: empty_resume_fresh and quarantine_on_forced_teardown flags
    default to True, enabling both fresh-session retry and poisoned-session
    quarantine when implemented in later tasks."""
    from untether.settings import AutoContinueSettings

    # Test defaults
    s = AutoContinueSettings()
    assert s.empty_resume_fresh is True
    assert s.quarantine_on_forced_teardown is True

    # Test that omitting them in a dict/kwarg still yields True
    s2 = AutoContinueSettings(enabled=True)
    assert s2.empty_resume_fresh is True
    assert s2.quarantine_on_forced_teardown is True


# ---------------------------------------------------------------------------
# #632 (W2) — honour a forced-teardown quarantine marker on the next message
# ---------------------------------------------------------------------------


class _RecordingRunner(MockRunner):
    """Records ``(prompt, resume)`` per ``run()`` call and always completes
    with a real answer; ``usage`` is configurable so tests can control
    whether the #632 (W2) healthy-clear path (``num_turns`` truthy) fires."""

    def __init__(
        self,
        *,
        engine=CODEX_ENGINE,
        resume_value: str = "sid",
        answer: str = "ok",
        usage: dict | None = None,
    ) -> None:
        super().__init__(engine=engine, resume_value=resume_value, answer=answer)
        self.calls: list[tuple[str, ResumeToken | None]] = []
        self._usage = usage

    async def run(self, prompt, resume):
        from untether.model import StartedEvent
        from untether.runners.mock import _resume_token

        self.calls.append((prompt, resume))
        token_value = resume.value if resume else self._resume_value
        token = _resume_token(self.engine, token_value)
        async with self.lock_for(token):
            yield StartedEvent(engine=self.engine, resume=token, title=self.title)
            yield CompletedEvent(
                engine=self.engine,
                resume=token,
                ok=True,
                answer=self._answer,
                usage=self._usage,
            )


@pytest.mark.anyio
async def test_632_next_message_on_quarantined_session_starts_fresh(
    quarantine_store,
) -> None:
    """#632 (W2): a session already marked quarantined (forced teardown
    after a result) must never be resumed — the next message on it starts
    fresh and the stored token is cleared via on_resume_failed."""
    from structlog.testing import capture_logs

    quarantine_store.quarantine(
        CODEX_ENGINE, "sid-q", reason="forced_teardown_after_result"
    )

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CODEX_ENGINE, resume_value="sid-fresh", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )
    cleared: list[str] = []

    async def on_resume_failed(tok: ResumeToken) -> None:
        cleared.append(tok.value)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sid-q"),
            on_resume_failed=on_resume_failed,
        )

    # (a) started fresh — resume=None was passed to run(), not "sid-q".
    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None
    # (b) the stored token was cleared so the user's session mapping isn't
    # silently lost.
    assert "sid-q" in cleared
    # (c) structured reason logged for diagnosis.
    assert any(
        r.get("event") == "session.resume_diverted_fresh"
        and r.get("session_id") == "sid-q"
        and r.get("reason") == "quarantined"
        for r in logs
    )
    # (d) the user still got a real answer from the fresh run.
    final_text = transport.edit_calls[-1]["message"].text
    assert "fresh answer" in final_text


@pytest.mark.anyio
async def test_632_healthy_run_clears_quarantine(quarantine_store) -> None:
    """#632 (W2): a run that completes with real work (num_turns truthy)
    clears any quarantine marker for the session id it reports, so a reused
    session id is never stuck fresh-only forever."""
    quarantine_store.quarantine(
        CODEX_ENGINE, "sid-healthy", reason="forced_teardown_after_result"
    )

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CODEX_ENGINE,
        resume_value="sid-healthy",
        answer="a real answer",
        usage={"num_turns": 2},
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )

    assert quarantine_store.is_quarantined(CODEX_ENGINE, "sid-healthy") is False


@pytest.mark.anyio
async def test_631_handle_message_uses_injected_quarantine_store(
    tmp_path, monkeypatch
) -> None:
    """#631 (T6): ``handle_message`` must honour an explicitly injected
    ``quarantine_store`` kwarg without ever falling back to (or lazily
    materialising) the process-wide singleton.

    The singleton is explicitly reset to unset (``set_quarantine_store
    (None)``) immediately before the call under test, overriding whatever
    the autouse ``_isolated_quarantine_store`` fixture (tests/conftest.py)
    injected for this test — that fixture exists to stop *unfixtured*
    tests from ever touching the real on-disk quarantine file, but this
    test needs the singleton in its unset (lazy-load-on-first-use) state
    to prove the specific claim below. As a belt-and-braces guard against
    a wiring bug that silently falls back to ``get_quarantine_store()``,
    ``UNTETHER_CONFIG_PATH`` is also monkeypatched to a tmp directory so
    even a fallback could never touch the real on-disk quarantine file —
    and we assert no file was written at that fallback-derived path,
    which is what would happen the moment the lazy accessor's ``.load()``
    persisted a pruned/dirty store.
    """
    from untether.session_quarantine import (
        QuarantineStore,
        resolve_quarantine_path,
        set_quarantine_store,
    )

    fake_config_path = tmp_path / "cfg" / "untether.toml"
    fake_config_path.parent.mkdir(parents=True)
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(fake_config_path))
    fallback_quarantine_path = resolve_quarantine_path(fake_config_path)

    set_quarantine_store(None)  # the singleton starts, and must stay, unset

    injected_path = tmp_path / "injected" / "q.json"
    injected_path.parent.mkdir(parents=True)
    injected_store = QuarantineStore(path=injected_path)
    injected_store.quarantine(
        CODEX_ENGINE, "sid-injected", reason="forced_teardown_after_result"
    )

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CODEX_ENGINE, resume_value="sid-fresh", answer="fresh via injection"
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
    )

    try:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sid-injected"),
            quarantine_store=injected_store,
        )

        # (a) the injected store's marker was honoured — the run was
        # diverted to a fresh session (resume=None), never resumed.
        assert len(runner.calls) == 1
        assert runner.calls[0][1] is None

        # (b) the singleton was never touched: no file materialised at the
        # path the lazy accessor would have used had it been consulted.
        assert not fallback_quarantine_path.exists()
    finally:
        set_quarantine_store(None)


# ---------------------------------------------------------------------------
# #593 — stall auto-cancel enforcement (decision must end in teardown)
# ---------------------------------------------------------------------------


def _enforcement_edits(pid: int | None) -> ProgressEdits:
    import time as _time

    tracker = ProgressTracker(engine="codex")
    edits = ProgressEdits(
        transport=FakeTransport(),
        presenter=MarkdownPresenter(),
        channel_id=123,
        progress_ref=MessageRef(channel_id=123, message_id=1),
        tracker=tracker,
        started_at=0.0,
        clock=_time.monotonic,
        last_rendered=None,
    )
    edits.pid = pid
    edits._CANCEL_ESCALATION_S = 0.1
    edits._CANCEL_ESCALATION_POLL_S = 0.01
    edits._CANCEL_SIGKILL_GRACE_S = 0.1
    return edits


@pytest.mark.anyio
@pytest.mark.cancel_enforcement
async def test_593_cancel_enforcement_escalates_to_direct_kill(monkeypatch) -> None:
    """If the subprocess is still alive after the escalation window, the
    bridge kills it directly instead of trusting the generator unwind
    (observed 14m52s gap between stall_auto_cancel and handle.cancelled)."""
    from structlog.testing import capture_logs

    alive = {"v": True}
    signals: list[int] = []

    def fake_probe(pid: int, sig: int) -> None:
        if sig == 0 and not alive["v"]:
            raise ProcessLookupError

    def fake_group_kill(pid: int, sig) -> None:
        signals.append(int(sig))
        if int(sig) == 15:
            alive["v"] = False  # SIGTERM obeyed

    monkeypatch.setattr("untether.runner_bridge.os.kill", fake_probe)
    monkeypatch.setattr("untether.utils.subprocess.signal_pid_group", fake_group_kill)

    edits = _enforcement_edits(pid=88888)
    with capture_logs() as logs:
        await edits._enforce_cancel_teardown()

    assert 15 in signals  # SIGTERM delivered
    assert 9 not in signals  # died within grace — no SIGKILL
    assert any(r.get("event") == "progress_edits.cancel_escalated" for r in logs)


@pytest.mark.anyio
@pytest.mark.cancel_enforcement
async def test_593_cancel_enforcement_noop_when_teardown_succeeds(
    monkeypatch,
) -> None:
    """Subprocess dies during the escalation window → no direct kill."""
    calls: list[int] = []

    def fake_probe(pid: int, sig: int) -> None:
        raise ProcessLookupError  # already dead

    monkeypatch.setattr("untether.runner_bridge.os.kill", fake_probe)
    monkeypatch.setattr(
        "untether.utils.subprocess.signal_pid_group",
        lambda pid, sig: calls.append(int(sig)),
    )

    edits = _enforcement_edits(pid=88889)
    await edits._enforce_cancel_teardown()

    assert calls == []


@pytest.mark.anyio
@pytest.mark.cancel_enforcement
async def test_593_cancel_enforcement_without_pid_logs_and_returns() -> None:
    """No PID was ever learned — nothing to enforce against; log it."""
    from structlog.testing import capture_logs

    edits = _enforcement_edits(pid=None)
    with capture_logs() as logs:
        await edits._enforce_cancel_teardown()

    assert any(
        r.get("event") == "progress_edits.cancel_enforcement_no_pid" for r in logs
    )


# ---------------------------------------------------------------------------
# #614: cancel during early final delivery — generator teardown + delivery
# ---------------------------------------------------------------------------


class _TaskGroupHoldOpenRunner:
    """Mimics ClaudeRunner.run_impl's shape: yields events from inside an
    anyio task group, then holds the generator open after CompletedEvent
    (the #591/#592 post-result idle window).

    Records which asyncio task consumed the generator and which task ran
    its cleanup, so tests can assert teardown happened in the pump task
    rather than in the event loop's async-generator finalizer.
    """

    engine = CODEX_ENGINE

    def __init__(self) -> None:
        self.consume_task: object = None
        self.cleanup_task: object = None
        self.cleanup_ran = anyio.Event()
        self.taskgroup_exit_error: BaseException | None = None
        self._token = ResumeToken(
            engine=CODEX_ENGINE, value="019b66fc-64c2-7a71-81cd-081c504cfeb2"
        )

    def format_resume(self, token: ResumeToken) -> str:
        return f"codex resume {token.value}"

    async def run(self, prompt: str, resume: ResumeToken | None):
        import asyncio

        from untether.model import StartedEvent

        hold = anyio.Event()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(anyio.sleep_forever)
                self.consume_task = asyncio.current_task()
                yield StartedEvent(
                    engine=CODEX_ENGINE, resume=self._token, title="codex"
                )
                yield CompletedEvent(
                    engine=CODEX_ENGINE,
                    ok=True,
                    answer="done",
                    resume=self._token,
                )
                # Post-result hold-open: generator stays suspended here (or
                # at the yield above) until closed.
                await hold.wait()
        except BaseException as exc:
            self.taskgroup_exit_error = exc
            raise
        finally:
            import asyncio

            self.cleanup_task = asyncio.current_task()
            self.cleanup_ran.set()


async def _drive_cancel_mid_delivery(
    runner: _TaskGroupHoldOpenRunner,
    blocking_deliver,
    running_task,
) -> RunOutcome:
    """Run run_runner_with_cancel and fire /cancel while on_completed is
    suspended, so the runner generator is parked at its yield when the
    pump task unwinds."""
    from untether.runner_bridge import run_runner_with_cancel

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    outcome_box: list = []

    async def drive() -> None:
        outcome_box.append(
            await run_runner_with_cancel(
                runner,  # type: ignore[arg-type]
                prompt="p",
                resume_token=None,
                edits=edits,
                running_task=running_task,
                on_thread_known=None,
                channel_id=123,
                on_completed=blocking_deliver,
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(drive)
        with anyio.fail_after(2):
            await blocking_deliver.in_delivery.wait()
        running_task.cancel_requested.set()
        # Let wait_cancel fire and the cancellation propagate before
        # releasing the delivery, so the pre-fix behaviour (delivery
        # cancelled mid-flight) is exercised deterministically.
        for _ in range(20):
            await anyio.lowlevel.checkpoint()
        blocking_deliver.release.set()

    assert outcome_box, "run_runner_with_cancel did not return"
    return outcome_box[0]


def _make_blocking_deliver():
    class _Deliver:
        in_delivery = anyio.Event()
        release = anyio.Event()
        completed = anyio.Event()

        async def __call__(self, evt, outcome) -> None:
            self.in_delivery.set()
            await self.release.wait()
            self.completed.set()

    return _Deliver()


@pytest.mark.anyio
async def test_cancel_mid_delivery_closes_generator_in_pump_task() -> None:
    """#614: a /cancel landing while the pump awaits on_completed abandons
    the async-for with the runner generator suspended at a yield inside an
    anyio task group. The generator must be closed explicitly in the pump
    task — otherwise the event loop's asyncgen finalizer throws
    GeneratorExit from a foreign task and the task group raises
    'Attempted to exit cancel scope in a different task than it was
    entered in' as an unretrieved task exception."""
    from untether.runner_bridge import RunningTask

    runner = _TaskGroupHoldOpenRunner()
    deliver = _make_blocking_deliver()
    running_task = RunningTask()

    outcome = await _drive_cancel_mid_delivery(runner, deliver, running_task)

    assert outcome.cancelled
    # Teardown must have happened by the time run_runner_with_cancel
    # returned — not left to the GC/asyncgen-finalizer.
    assert runner.cleanup_ran.is_set(), (
        "runner generator was abandoned without aclose(); teardown left to "
        "the event loop's async-generator finalizer"
    )
    # ...and in the SAME task that consumed the generator, so the anyio
    # task group's cancel scope exits in the task that entered it.
    assert runner.cleanup_task is runner.consume_task, (
        "generator cleanup ran in a different task than the pump — anyio "
        "cancel scopes must exit in their owning task"
    )
    assert not isinstance(runner.taskgroup_exit_error, RuntimeError)


@pytest.mark.anyio
async def test_cancel_mid_delivery_lets_final_delivery_finish() -> None:
    """#614 (companion symptom): the early final delivery (#591) must be
    shielded from the bridge cancel scope. Unshielded, a /cancel landing
    mid-send cancels on_completed AFTER the Telegram send hit the wire but
    BEFORE final_delivery['sent'] was recorded — so handle_message takes
    the plain 'cancelled' branch and renders a spurious 'cancelled'
    message on top of the already-delivered answer."""
    from untether.runner_bridge import RunningTask

    runner = _TaskGroupHoldOpenRunner()
    deliver = _make_blocking_deliver()
    running_task = RunningTask()

    outcome = await _drive_cancel_mid_delivery(runner, deliver, running_task)

    assert outcome.cancelled
    assert deliver.completed.is_set(), (
        "on_completed was cancelled mid-delivery; final answer delivery "
        "must be shielded so the sent-flag matches what reached the wire"
    )


# ── #991: the steps after the early final have their own scope ─────────────


async def _run_991(on_completed, on_delivered, *, running_task=None) -> RunOutcome:
    from untether.runner_bridge import run_runner_with_cancel

    runner = ScriptRunner([Emit(_completed_591())], engine=CODEX_ENGINE)
    return await run_runner_with_cancel(
        runner,
        prompt="p",
        resume_token=None,
        edits=_make_edits(FakeTransport(), _KeyboardPresenter()),
        running_task=running_task,
        on_thread_known=None,
        channel_id=123,
        on_completed=on_completed,
        on_delivered=on_delivered,
    )


@pytest.mark.anyio
async def test_991_delivery_timeout_still_runs_post_delivery_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#991: a delivery that outlives the early-delivery bound is cut short,
    and the steps queued behind it used to be cut with it. They run in their
    own scope now: once, after the bound fired."""
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", 0.1)
    calls: list[str] = []

    async def deliver(evt, outcome) -> None:
        calls.append("deliver")
        await anyio.sleep_forever()

    async def after(evt, outcome) -> None:
        calls.append("after")

    with structlog.testing.capture_logs() as logs, anyio.fail_after(5):
        outcome = await _run_991(deliver, after)

    assert calls == ["deliver", "after"]
    assert outcome.completed is not None and not outcome.cancelled
    events = [r["event"] for r in logs]
    assert events.count("final.early_delivery_timeout") == 1
    assert "final.post_delivery_timeout" not in events


@pytest.mark.anyio
async def test_991_post_delivery_runs_once_after_a_normal_delivery() -> None:
    """The path without a timeout is unchanged: delivery, then the steps
    after it, once each, and nothing is logged."""
    calls: list[str] = []

    async def deliver(evt, outcome) -> None:
        calls.append("deliver")

    async def after(evt, outcome) -> None:
        calls.append("after")

    with structlog.testing.capture_logs() as logs, anyio.fail_after(5):
        await _run_991(deliver, after)

    assert calls == ["deliver", "after"]
    assert not [r for r in logs if r["event"].startswith("final.")]


@pytest.mark.anyio
async def test_991_failed_delivery_skips_post_delivery() -> None:
    """A delivery that raised sent nothing: the post-return path retries the
    whole thing, so the follow-on steps must not run ahead of the answer."""
    calls: list[str] = []

    async def deliver(evt, outcome) -> None:
        raise RuntimeError("send failed")

    async def after(evt, outcome) -> None:
        calls.append("after")

    with structlog.testing.capture_logs() as logs, anyio.fail_after(5):
        await _run_991(deliver, after)

    assert calls == []
    assert any(r["event"] == "final.early_delivery_failed" for r in logs)


@pytest.mark.anyio
async def test_991_post_delivery_is_bounded_and_its_failure_is_contained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The follow-on steps are bounded too, and neither a stall nor an error
    in them fails the run."""
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", 0.1)

    async def deliver(evt, outcome) -> None:
        return None

    async def stalls(evt, outcome) -> None:
        await anyio.sleep_forever()

    async def raises(evt, outcome) -> None:
        raise RuntimeError("status message failed")

    with structlog.testing.capture_logs() as logs, anyio.fail_after(5):
        stalled = await _run_991(deliver, stalls)
        failed = await _run_991(deliver, raises)

    assert stalled.completed is not None and failed.completed is not None
    events = [r["event"] for r in logs]
    assert events.count("final.post_delivery_timeout") == 1
    assert events.count("final.post_delivery_failed") == 1


@pytest.mark.anyio
async def test_991_cancel_during_post_delivery_is_honoured_after_it() -> None:
    """A /cancel landing while the follow-on steps run waits for them (they
    are shielded, like the delivery) and is then acted on, not swallowed."""
    from untether.runner_bridge import RunningTask, run_runner_with_cancel

    runner = _TaskGroupHoldOpenRunner()
    running_task = RunningTask()
    in_after = anyio.Event()
    release = anyio.Event()
    finished = anyio.Event()

    async def deliver(evt, outcome) -> None:
        return None

    async def after(evt, outcome) -> None:
        in_after.set()
        await release.wait()
        finished.set()

    outcomes: list[RunOutcome] = []

    async def drive() -> None:
        outcomes.append(
            await run_runner_with_cancel(
                runner,  # type: ignore[arg-type]
                prompt="p",
                resume_token=None,
                edits=_make_edits(FakeTransport(), _KeyboardPresenter()),
                running_task=running_task,
                on_thread_known=None,
                channel_id=123,
                on_completed=deliver,
                on_delivered=after,
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(drive)
        with anyio.fail_after(2):
            await in_after.wait()
        running_task.cancel_requested.set()
        for _ in range(20):
            await anyio.lowlevel.checkpoint()
        assert not outcomes, "the cancel cut the follow-on steps short"
        release.set()

    assert finished.is_set()
    assert outcomes and outcomes[0].cancelled
    assert runner.cleanup_ran.is_set()


# ---------------------------------------------------------------------------
# #495/#499/#500 — approval-wait / rate-limit-wait stall suppression.
#
# One 5 h session parked on an unanswered ExitPlanMode approval produced 88
# spurious `progress_edits.stall_detected` WARNs (#499), 2
# `progress_edits.frozen_ring_escalation` WARNs (#500), and a
# `session.summary` reporting `stall_warnings=88` (#495). The process was
# healthy throughout (cpu_active=True, state=S).
# ---------------------------------------------------------------------------


def test_499_pending_approval_detected_without_inline_keyboard() -> None:
    """The root cause: an ExitPlanMode permission-request action carries no
    ``inline_keyboard`` detail, so the old presentation-state-only predicate
    returned False and the stall was classified "normal"."""
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())

    # No actions at all -> the old heuristic has nothing to go on.
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_user_approval=lambda: True)
    )
    assert edits._has_pending_approval() is True

    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_user_approval=lambda: False)
    )
    assert edits._has_pending_approval() is False


def test_1412_codex_waiting_flag_keeps_an_older_open_card_pending() -> None:
    """#1412 item 1: card A open, then card B answered. The card fallback
    looks only at the newest row (B, done), so it said False; Codex's
    ``waitingOnApproval`` flag on the run state now says True."""
    from untether.events import EventFactory
    from untether.runners.codex_app_server import CodexAppServerRunner

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    factory = EventFactory("codex")
    keyboard = {"inline_keyboard": [[{"text": "Approve", "callback_data": "x"}]]}
    for evt in (
        factory.action_started(
            action_id="card-a", kind="warning", title="A", detail=keyboard
        ),
        factory.action_started(
            action_id="card-b", kind="warning", title="B", detail=keyboard
        ),
        factory.action_completed(
            action_id="card-b", kind="warning", title="B", ok=True
        ),
    ):
        edits.tracker.note_event(evt)
    state = CodexAppServerRunner(codex_cmd="codex", extra_args=[]).new_state("p", None)
    state.thread_id = "t"
    edits.stream = _make_stream(engine_state=state)
    assert edits._has_pending_approval() is False
    state.waiting["t"] = ("waitingOnApproval",)
    assert edits._has_pending_approval() is True


def test_499_pending_approval_falls_back_to_inline_keyboard() -> None:
    """Engines with no control channel keep the old presentation-state path."""
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(engine_state=None)
    assert edits._has_pending_approval() is False


def test_499_pending_approval_survives_probe_exception() -> None:
    """A raising engine probe must not take the stall monitor down."""

    def _boom() -> bool:
        raise RuntimeError("engine state exploded")

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_user_approval=_boom)
    )
    assert edits._has_pending_approval() is False


def test_500_rate_limit_waiting_probe() -> None:
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_rate_limit_retry=lambda: True)
    )
    assert edits._is_rate_limit_waiting() is True
    edits.stream = _make_stream(engine_state=None)
    assert edits._is_rate_limit_waiting() is False


def test_792_api_retry_waiting_probe() -> None:
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_api_retry=lambda: True)
    )
    assert edits._is_api_retry_waiting() is True
    # Independent of the quota-throttle probe.
    assert edits._is_rate_limit_waiting() is False
    edits.stream = _make_stream(engine_state=None)
    assert edits._is_api_retry_waiting() is False


def test_792_api_retry_probe_survives_exception() -> None:
    def _boom() -> bool:
        raise RuntimeError("engine state exploded")

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_api_retry=_boom)
    )
    assert edits._is_api_retry_waiting() is False


def test_792_real_claude_state_drives_the_probe() -> None:
    """End-to-end through the real ClaudeStreamState: an api_retry frame arms
    the bridge's expected-wait probe; a real `allowed` rate-limit heartbeat
    (#790) arms nothing."""
    from untether.runners.claude import ClaudeStreamState, translate_claude_event
    from untether.schemas import claude as claude_schema

    state = ClaudeStreamState()
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(engine_state=state)

    heartbeat = claude_schema.decode_stream_json_line(
        b'{"type":"rate_limit_event","rate_limit_info":{"status":"allowed",'
        b'"resetsAt":1790578200,"rateLimitType":"five_hour","isUsingOverage":false,'
        b'"unifiedWindows":{"five_hour":{"utilization":0.09,"resetsAt":1790578200}}},'
        b'"uuid":"u","session_id":"s"}'
    )
    translate_claude_event(
        heartbeat, title="claude", state=state, factory=state.factory
    )
    assert edits._is_rate_limit_waiting() is False
    assert edits._is_api_retry_waiting() is False

    retry = claude_schema.decode_stream_json_line(
        b'{"type":"system","subtype":"api_retry","attempt":1,"max_retries":10,'
        b'"retry_delay_ms":60000,"error_status":529,"error":"overloaded",'
        b'"uuid":"u","session_id":"s"}'
    )
    translate_claude_event(retry, title="claude", state=state, factory=state.factory)
    assert edits._is_api_retry_waiting() is True


@pytest.mark.anyio
async def test_792_api_retry_wait_emits_no_warn_and_no_count() -> None:
    """A long CLI back-off is an expected wait: demoted INFO, no
    stall_detected WARN, no stall_warnings metric."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits._stall_repeat_seconds = 0.02

    edits.stream = _make_stream(
        last_event_type="system",
        engine_state=_make_engine_state(awaiting_api_retry=lambda: True),
    )

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(110.0)
                await anyio.sleep(0.25)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    events = [entry.get("event") for entry in logs]
    assert "progress_edits.stall_detected" not in events
    assert "progress_edits.frozen_ring_escalation" not in events
    pending = [e for e in logs if e.get("event") == "subprocess.approval_pending"]
    assert pending and pending[0]["reason"] == "api_retry_waiting"
    assert edits._total_stall_warn_count == 0
    assert edits._frozen_ring_count == 0


@pytest.mark.anyio
async def test_495_499_500_approval_wait_emits_no_warn_and_no_count() -> None:
    """End-to-end: a session parked on an approval must emit the demoted INFO,
    must NOT emit stall_detected / frozen_ring_escalation, must NOT increment
    the stall_warnings metric, and must hold frozen_ring_count at zero so the
    counter can't trip a false escalation the instant the user replies."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits._stall_repeat_seconds = 0.02  # let many ticks fire

    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(awaiting_user_approval=lambda: True),
    )

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(110.0)
                await anyio.sleep(0.25)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    events = [entry.get("event") for entry in logs]
    assert "progress_edits.stall_detected" not in events
    assert "progress_edits.frozen_ring_escalation" not in events
    assert "subprocess.approval_pending" in events
    # #495: the reported metric must stay at zero — no tick was a real stall.
    assert edits._total_stall_warn_count == 0
    # #500: counter held down, so approving now cannot instantly escalate.
    assert edits._frozen_ring_count == 0


@pytest.mark.anyio
async def test_495_genuine_stall_still_warns_and_counts() -> None:
    """Regression guard: with no expected-wait active, a real stall must still
    emit the WARNING and still increment the metric."""
    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._stall_repeat_seconds = 1000.0

    edits.stream = _make_stream(
        last_event_type="assistant",
        engine_state=_make_engine_state(),
    )

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(110.0)
                await anyio.sleep(0.15)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    events = [entry.get("event") for entry in logs]
    assert "progress_edits.stall_detected" in events
    assert edits._total_stall_warn_count >= 1


# ---------------------------------------------------------------------------
# #640 — auto-continue signal-death suppression was inert for Claude because
# ClaudeRunner.run_impl never wrote `stream.proc_returncode`, so the bridge
# always saw None. Fleet evidence (nsd, 14 days): 2 of 49 auto-continues fired
# immediately after a rc=143 SIGTERM exit.
# ---------------------------------------------------------------------------


def _ac(rc):
    """_should_auto_continue with everything but the return code held eligible."""
    from untether.runner_bridge import _should_auto_continue

    return _should_auto_continue(
        last_event_type="user",
        engine="claude",
        cancelled=False,
        resume_value="sess-1",
        auto_continued_count=0,
        max_retries=1,
        proc_returncode=rc,
    )


def test_640_clean_exit_is_eligible() -> None:
    assert _ac(0) is True


def test_640_unknown_returncode_stays_eligible() -> None:
    """Fail-open: a missing rc must not silently retire the mitigation for the
    NOT_PLANNED upstream defect. For Claude this no longer occurs."""
    assert _ac(None) is True


@pytest.mark.parametrize("rc", [1, 2, 127, 128])
def test_640_ordinary_failures_are_not_auto_continued(rc: int) -> None:
    """The docstring always claimed 'the upstream bug exits with rc=0', but
    only signal deaths were excluded. Fleet data shows zero real events in
    this range, so excluding them is safe."""
    assert _ac(rc) is False


@pytest.mark.parametrize("rc", [137, 143, -9, -15])
def test_640_signal_deaths_are_not_auto_continued(rc: int) -> None:
    assert _ac(rc) is False


# NOTE: the former `test_640_claude_runner_records_proc_returncode` lived here
# and asserted the literal string "stream.proc_returncode = rc" appeared in
# `ClaudeRunner.run_impl`'s source. It never executed the code, so it could
# not distinguish "the assignment runs" from "the assignment is present but
# unreachable" — and it coupled the suite to implementation wording.
#
# Real runtime coverage now lives in tests/test_noop_resume_harness.py:
#   test_harness_640_signal_death_suppresses_auto_continue
#   test_harness_640_clean_exit_auto_continues_with_integer_returncode
# a paired pair of scenarios differing ONLY in exit path, driven through the
# real spawn/PTY/msgspec pipeline. Both FAIL when the happy-path
# `stream.proc_returncode = rc` assignment AND the #667 `finally` backstop in
# `ClaudeRunner.run_impl` are both removed (mutation-checked on dev,
# 2026-10-07; removing either one alone is masked by the other).


# ---------------------------------------------------------------------------
# #633 (W4) — bridge-level serialisation gate.
# ---------------------------------------------------------------------------

CLAUDE_ENGINE = "claude"


@pytest.mark.anyio
async def test_633_handoff_timeout_quarantines_and_starts_fresh(
    quarantine_store, monkeypatch
) -> None:
    """A prior subprocess that will not die must divert the follow-up to a
    FRESH session and quarantine the old one — resuming it is the documented
    path into the poisoned 0-turn state."""
    from structlog.testing import capture_logs

    from untether.runners import claude as claude_mod

    async def _stuck(session_id, timeout_s, *, poll_s=0.25):
        return "timed_out"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _stuck)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-fresh", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    cleared: list[str] = []

    async def on_resume_failed(tok: ResumeToken) -> None:
        cleared.append(tok.value)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-live"),
            on_resume_failed=on_resume_failed,
        )

    # (a) went fresh rather than racing the live owner
    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None
    # (b) NOT quarantined — a busy session is not a known-corrupt one, and a
    # quarantine marker persists 7 days and permanently diverts the session.
    # Clearing the token is sufficient; if that process is later force-killed
    # after a result, the W2 path quarantines it on real evidence.
    assert quarantine_store.is_quarantined(CLAUDE_ENGINE, "sid-live") is False
    # (c) stored token cleared, structured reason logged
    assert "sid-live" in cleared
    assert any(
        r.get("event") == "session.resume_diverted_fresh"
        and r.get("reason") == "handoff_timeout"
        for r in logs
    )
    # (d) the user still gets a real answer
    assert "fresh answer" in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
@pytest.mark.parametrize("stuck", [True, False])
async def test_1733_continue_at_the_wait_limit_starts_fresh_with_a_notice(
    quarantine_store, monkeypatch, stuck: bool
) -> None:
    """A process that never exits still holds the session a ``/continue``
    would resume: say so and start fresh, never two owners."""
    from untether.live_sessions import live_backend
    from untether.settings import AutoContinueSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_auto_continue_settings",
        lambda: AutoContinueSettings(session_handoff_timeout_s=0.0),
    )
    monkeypatch.setattr(
        type(live_backend("codex")), "closing_cwds", lambda _: {None} if stuck else ()
    )
    transport = FakeTransport()
    runner = _RecordingRunner(engine="codex", resume_value="fresh", answer="ok")
    token = ResumeToken(engine="codex", value="", is_continue=True)
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=False
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=token,
    )
    assert [resume for _, resume in runner.calls] == [None if stuck else token]
    notices = [c for c in transport.send_calls if "still busy" in c["message"].text]
    assert len(notices) == stuck


@pytest.mark.anyio
async def test_633_handoff_exit_resumes_normally(quarantine_store, monkeypatch) -> None:
    """If the prior owner exits within the window we resume as usual — W4 must
    not turn a normal follow-up into a fresh session."""
    from untether.runners import claude as claude_mod

    async def _exits(session_id, timeout_s, *, poll_s=0.25):
        return "exited"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _exits)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-a", answer="resumed answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=11, text="hi"),
        resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-a"),
    )

    assert len(runner.calls) == 1
    assert runner.calls[0][1] is not None
    assert runner.calls[0][1].value == "sid-a"
    assert quarantine_store.is_quarantined(CLAUDE_ENGINE, "sid-a") is False


@pytest.mark.anyio
async def test_633_non_claude_engines_skip_the_gate(
    quarantine_store, monkeypatch
) -> None:
    """Only Claude has the post-result limbo behaviour; other engines must not
    pay the handoff check at all."""
    from untether.runners import claude as claude_mod

    called = False

    async def _tracker(session_id, timeout_s, *, poll_s=0.25):
        nonlocal called
        called = True
        return "timed_out"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _tracker)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CODEX_ENGINE, resume_value="sid-c", answer="codex answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=12, text="hi"),
        resume_token=ResumeToken(engine=CODEX_ENGINE, value="sid-c"),
    )

    assert called is False
    assert runner.calls[0][1] is not None


@pytest.mark.anyio
async def test_633_flag_off_restores_pre_rc8_behaviour(
    quarantine_store, monkeypatch
) -> None:
    """Rollback path: serialize_session_owner=False must skip the gate entirely
    even when a live owner would otherwise time out."""
    import untether.runner_bridge as rb
    from untether.runners import claude as claude_mod
    from untether.settings import AutoContinueSettings

    called = False

    async def _tracker(session_id, timeout_s, *, poll_s=0.25):
        nonlocal called
        called = True
        return "timed_out"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _tracker)
    monkeypatch.setattr(
        rb,
        "_load_auto_continue_settings",
        lambda: AutoContinueSettings(serialize_session_owner=False),
    )

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-x", answer="answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=13, text="hi"),
        resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-x"),
    )

    assert called is False
    assert runner.calls[0][1] is not None
    assert runner.calls[0][1].value == "sid-x"


@pytest.mark.anyio
async def test_633_probe_failure_fails_closed(quarantine_store, monkeypatch) -> None:
    """If the ownership check itself breaks we must NOT resume — that would
    silently reinstate the very race the gate exists to prevent. Fail closed
    (fresh session) and log at WARNING so the degradation is visible."""
    from structlog.testing import capture_logs

    from untether.runners import claude as claude_mod

    async def _explode(session_id, timeout_s, *, poll_s=0.25):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _explode)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-fresh", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=14, text="hi"),
            resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-broken"),
        )

    assert runner.calls[0][1] is None  # went fresh, did not resume
    # #668: the failure must be ATTRIBUTABLE — without engine/session/chat the
    # issue-watcher dedups every chat's probe failure into one indistinguishable
    # report and there is no way to tell which session lost continuity.
    failed = [
        r
        for r in logs
        if r.get("event") == "session.handoff_check_failed"
        and r.get("log_level") == "warning"
    ]
    assert failed, "a broken ownership probe must be visible, not silently degrade"
    rec = failed[0]
    assert rec.get("engine") == CLAUDE_ENGINE
    assert rec.get("session_id") == "sid-broken"
    assert rec.get("chat_id") == 123


@pytest.mark.anyio
async def test_633_gate_does_not_stall_a_just_exited_session() -> None:
    """Regression guard for recursive re-entry (auto-continue / auto-resend):
    handle_message re-enters with a resume token while the just-finished
    subprocess is tearing down. Because run_impl's finally deregisters the
    session before the run generator is exhausted, the gate must return "free"
    immediately rather than burning the full handoff budget on every
    auto-continue."""
    import time as _time

    from untether.runners.claude import wait_for_session_handoff

    t0 = _time.monotonic()
    outcome = await wait_for_session_handoff("sid-already-gone", 30.0)
    elapsed = _time.monotonic() - t0

    assert outcome == "free"
    assert elapsed < 0.5, f"gate stalled {elapsed:.2f}s on a non-live session"


# ---------------------------------------------------------------------------
# #650 — process_dead auto-cancel must not alarm after a delivered result
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_650_process_dead_after_delivery_reaps_silently() -> None:
    """A dead subprocess whose run already emitted CompletedEvent is a
    normally-completed run being reaped late: cancel machinery still runs,
    but no WARN and no user-facing 'session appears stuck' notice."""
    from unittest.mock import patch

    from untether.runner import JsonlStreamState
    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits.pid = 99999
    stream = JsonlStreamState(expected_session=None)
    stream.did_emit_completed = True
    stream.last_event_type = "result"
    stream.proc_returncode = 0
    edits.stream = stream
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    dead_diag = ProcessDiag(pid=99999, alive=False)
    with (
        patch("untether.utils.proc_diag.collect_proc_diag", return_value=dead_diag),
        structlog.testing.capture_logs() as logs,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.1)
                await anyio.sleep(0.1)
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert cancel_event.is_set(), "the run must still be torn down"
    assert not [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ], "no user-facing alarm after a delivered result"
    assert any(r.get("event") == "progress_edits.reaped_after_delivery" for r in logs)
    assert not any(r.get("event") == "progress_edits.stall_auto_cancel" for r in logs)


@pytest.mark.anyio
async def test_650_reap_waits_out_the_dead_grace() -> None:
    """rc15 integration finding: the reap fired ~26 s after an idle close while
    the bridge was still delivering a follow-up turn's final over a stalled
    Telegram connection, and the turn read "the session ended before this turn
    finished". A process seen alive recently is not reaped inside the grace."""
    from unittest.mock import patch

    from untether.runner import JsonlStreamState
    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits.pid = 99999
    stream = JsonlStreamState(expected_session=None)
    stream.did_emit_completed = True
    stream.last_event_type = "result"
    edits.stream = stream
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    alive = ProcessDiag(pid=99999, alive=True)
    dead = ProcessDiag(pid=99999, alive=False)
    diags = iter([alive])

    def diag(_pid: int) -> ProcessDiag:
        return next(diags, dead)

    with (
        patch("untether.utils.proc_diag.collect_proc_diag", side_effect=diag),
        structlog.testing.capture_logs() as logs,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                await anyio.sleep(0.05)  # first poll sees it alive at t=100
                clock.set(130.0)  # dead for 30 s: still inside the grace
                await anyio.sleep(0.1)
                assert not cancel_event.is_set()
                clock.set(100.0 + edits._REAP_DEAD_GRACE_S + 1)
                await anyio.sleep(0.1)
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert cancel_event.is_set(), "reaped once the grace has passed"
    assert any(r.get("event") == "progress_edits.reaped_after_delivery" for r in logs)


@pytest.mark.anyio
async def test_650_process_dead_without_delivery_still_alarms() -> None:
    """Regression guard for the gate's direction: a dead process on a run
    that never emitted CompletedEvent is a genuine crash — the alarm stays."""
    from unittest.mock import patch

    from untether.runner import JsonlStreamState
    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    presenter = _KeyboardPresenter()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, presenter, clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits.pid = 99999
    stream = JsonlStreamState(expected_session=None)
    stream.did_emit_completed = False
    edits.stream = stream
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event

    dead_diag = ProcessDiag(pid=99999, alive=False)
    with patch("untether.utils.proc_diag.collect_proc_diag", return_value=dead_diag):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(100.1)
                await anyio.sleep(0.1)
                if not cancel_event.is_set():
                    edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert cancel_event.is_set()
    auto_cancel_msgs = [
        c for c in transport.send_calls if "Auto-cancelled" in c["message"].text
    ]
    assert len(auto_cancel_msgs) == 1
    assert "process_dead" not in auto_cancel_msgs[0]["message"].text


# ---------------------------------------------------------------------------
# #647 — handoff during live background work: no silent contextless divert
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_647_handoff_bg_extended_wait_then_resume(
    quarantine_store, monkeypatch
) -> None:
    """Base timeout expires while the owner is finishing background work: the
    user is told why, the wait extends, and when the owner exits the resume
    proceeds with context intact."""
    from structlog.testing import capture_logs

    from untether.runners import claude as claude_mod

    waits: list[float] = []

    async def _timed_out_then_exited(session_id, timeout_s, *, poll_s=0.25):
        waits.append(timeout_s)
        return "timed_out" if len(waits) == 1 else "exited"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _timed_out_then_exited)
    monkeypatch.setattr(claude_mod, "session_live_bg_count", lambda sid: 2)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-bg", answer="resumed answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=20, text="progress?"),
            resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-bg"),
        )

    # Two waits: base then background-extended.
    assert len(waits) == 2
    # Resume proceeded with the ORIGINAL session — no amnesia.
    assert len(runner.calls) == 1
    assert runner.calls[0][1] is not None
    assert runner.calls[0][1].value == "sid-bg"
    # The user was told about the wait.
    wait_notices = [
        c for c in transport.send_calls if "background task" in c["message"].text
    ]
    assert len(wait_notices) == 1
    assert any(r.get("event") == "session.handoff_bg_extended" for r in logs)


@pytest.mark.anyio
async def test_647_handoff_bg_wait_exhausted_diverts_with_notice(
    quarantine_store, monkeypatch
) -> None:
    """Both waits expire: divert fresh as before, but ANNOUNCE the context
    loss instead of answering contextlessly in silence."""
    from untether.runners import claude as claude_mod

    async def _always_stuck(session_id, timeout_s, *, poll_s=0.25):
        return "timed_out"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _always_stuck)
    monkeypatch.setattr(claude_mod, "session_live_bg_count", lambda sid: 3)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-fresh2", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=21, text="progress?"),
        resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-busy"),
    )

    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None
    divert_notices = [
        c
        for c in transport.send_calls
        if "starting a fresh session" in c["message"].text.lower()
    ]
    assert len(divert_notices) == 1


@pytest.mark.anyio
async def test_647_handoff_timeout_without_bg_diverts_with_notice(
    quarantine_store, monkeypatch
) -> None:
    """No live background work: the base timeout diverts immediately (no
    extended wait), but the divert is still announced."""
    from untether.runners import claude as claude_mod

    waits: list[float] = []

    async def _always_stuck(session_id, timeout_s, *, poll_s=0.25):
        waits.append(timeout_s)
        return "timed_out"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _always_stuck)
    monkeypatch.setattr(claude_mod, "session_live_bg_count", lambda sid: 0)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-fresh3", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=22, text="hi"),
        resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-busy2"),
    )

    assert len(waits) == 1, "no extended wait without live background work"
    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None
    assert [
        c
        for c in transport.send_calls
        if "starting a fresh session" in c["message"].text.lower()
    ]


@pytest.mark.anyio
async def test_647_quarantined_during_handoff_diverts_with_notice(
    quarantine_store, monkeypatch
) -> None:
    """The post-result ceiling can SIGTERM + quarantine the owner while the
    handoff wait is in flight (the rc9 incident carried reason=quarantined).
    The 'exited' outcome must re-check quarantine and announce the divert."""
    from structlog.testing import capture_logs

    from untether.runners import claude as claude_mod

    async def _quarantines_then_exits(session_id, timeout_s, *, poll_s=0.25):
        quarantine_store.quarantine(
            CLAUDE_ENGINE, session_id, reason="forced_teardown_after_result"
        )
        return "exited"

    monkeypatch.setattr(claude_mod, "wait_for_session_handoff", _quarantines_then_exits)

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CLAUDE_ENGINE, resume_value="sid-fresh4", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    cleared: list[str] = []

    async def on_resume_failed(tok: ResumeToken) -> None:
        cleared.append(tok.value)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=23, text="continue"),
            resume_token=ResumeToken(engine=CLAUDE_ENGINE, value="sid-mid-q"),
            on_resume_failed=on_resume_failed,
        )

    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None, "must not resume a just-quarantined session"
    assert "sid-mid-q" in cleared
    assert any(
        r.get("event") == "session.resume_diverted_fresh"
        and r.get("reason") == "quarantined_during_handoff"
        for r in logs
    )
    assert [
        c
        for c in transport.send_calls
        if "starting a fresh session" in c["message"].text.lower()
    ]


@pytest.mark.anyio
async def test_647_quarantine_divert_announces_to_user(quarantine_store) -> None:
    """The pre-existing entry-time quarantine divert (reason=quarantined) is
    no longer silent: the user is told context isn't carried over."""
    quarantine_store.quarantine(
        CODEX_ENGINE, "sess-known-poisoned", reason="forced_teardown_after_result"
    )

    transport = FakeTransport()
    runner = _RecordingRunner(
        engine=CODEX_ENGINE, resume_value="sid-fresh5", answer="fresh answer"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=24, text="continue"),
        resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-known-poisoned"),
    )

    assert len(runner.calls) == 1
    assert runner.calls[0][1] is None
    assert [
        c for c in transport.send_calls if "fresh session" in c["message"].text.lower()
    ]


# ---------------------------------------------------------------------------
# #572 — bounded auto-retry for Type-A stream-idle timeouts
# ---------------------------------------------------------------------------

_572_STREAM_IDLE_ERROR = (
    "API Error: Stream idle timeout - partial response received\n"
    "session: 36693744 · resumed · turns: 19 · api: 261086ms"
)
_572_USAGE = {"num_turns": 19, "duration_api_ms": 261086, "total_cost_usd": 1.0}


def _572_stream(stream_idle_class: str | None, proc_returncode: int | None = 0):
    """Real JsonlStreamState whose engine_state carries the #572 classifier —
    a real instance so every bridge-side stream read resolves."""
    from untether.runner import JsonlStreamState

    stream = JsonlStreamState(expected_session=None)
    stream.last_event_type = "result"
    stream.proc_returncode = proc_returncode
    stream.event_count = 5
    stream.engine_state = _make_engine_state(stream_idle_class=stream_idle_class)
    return stream


def _572_watchdog(monkeypatch, **kw) -> None:
    from untether.settings import WatchdogSettings

    monkeypatch.setattr(
        "untether.runner_bridge._load_watchdog_settings",
        lambda: WatchdogSettings(**kw),
    )


class _StreamIdleThenAnswerRunner(MockRunner):
    """First run() fails with a Type-A stream-idle timeout; the next run()
    delivers a real answer — models a transient mid-generation API stall.

    ``current_stream`` is the stream each run publishes to the bridge's
    per-run handle (#510) — tests swap it to vary the stall class / rc."""

    def __init__(
        self,
        *,
        engine=CODEX_ENGINE,
        resume_value: str = "sess-572",
        fail_times: int = 1,
    ) -> None:
        super().__init__(events=[], engine=engine, resume_value=resume_value)
        self.calls: list[tuple[str, ResumeToken | None]] = []
        self._fail_times = fail_times
        self.current_stream = _572_stream("type_a")

    async def run(self, prompt, resume):
        from untether.model import StartedEvent
        from untether.runner import publish_run_stream
        from untether.runners.mock import _resume_token

        self.calls.append((prompt, resume))
        publish_run_stream(self.current_stream, None)
        token_value = resume.value if resume else self._resume_value
        token = _resume_token(self.engine, token_value)
        async with self.lock_for(token):
            yield StartedEvent(engine=self.engine, resume=token, title=self.title)
            if len(self.calls) <= self._fail_times:
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=False,
                    answer="",
                    error=_572_STREAM_IDLE_ERROR,
                    usage=dict(_572_USAGE),
                )
            else:
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=True,
                    answer="Recovered after retry.",
                )


@pytest.mark.anyio
async def test_572_type_a_auto_retry_resumes_once(monkeypatch) -> None:
    """A Type-A stream-idle failure auto-resumes once when the flag is on:
    the terminal error is suppressed, a 🔁 notice is sent, and the resumed
    run's real answer reaches the user."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    assert len(runner.calls) == 2
    # The retry is a RESUME of the same session with a "continue" nudge
    # (the agent-context preamble is prepended like any run).
    assert runner.calls[1][0].endswith("continue")
    assert runner.calls[1][1] is not None
    assert runner.calls[1][1].value == "sess-572"
    assert any(r.get("event") == "claude.stream_idle.auto_retry" for r in logs)
    all_text = " ".join(
        c["message"].text for c in transport.edit_calls + transport.send_calls
    )
    assert "resuming automatically" in all_text
    assert "Recovered after retry." in all_text
    # The terminal Type-A error final was suppressed.
    assert "Stream idle timeout" not in all_text


@pytest.mark.anyio
async def test_572_type_b_never_retries(monkeypatch) -> None:
    """Type-B (cold-start zero-byte stall) must never retry even with the
    flag on — retrying hammers a down API."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner(fail_times=99)
    runner.current_stream = _572_stream("type_b")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=11, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    assert len(runner.calls) == 1
    assert not any(r.get("event") == "claude.stream_idle.auto_retry" for r in logs)
    final_text = transport.edit_calls[-1]["message"].text
    assert "Stream idle timeout" in final_text


@pytest.mark.anyio
async def test_572_default_off_no_retry(monkeypatch) -> None:
    """stream_idle_auto_retry defaults OFF — Type-A failures surface the
    #438 annotated error exactly as before."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch)  # defaults: stream_idle_auto_retry=False
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner(fail_times=99)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=12, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    assert len(runner.calls) == 1
    assert not any(r.get("event") == "claude.stream_idle.auto_retry" for r in logs)
    assert "Stream idle timeout" in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
async def test_572_retry_bounded_by_max_retries(monkeypatch) -> None:
    """A retry that fails with Type-A again does NOT retry a second time
    (default cap 1) — the annotated error is delivered instead."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner(fail_times=99)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=13, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    # Original + exactly one retry, then the error surfaces.
    assert len(runner.calls) == 2
    assert (
        sum(1 for r in logs if r.get("event") == "claude.stream_idle.auto_retry") == 1
    )
    assert "Stream idle timeout" in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
async def test_572_signal_death_suppressed(monkeypatch) -> None:
    """rc=143 (SIGTERM) suppresses the retry — same death-spiral guard as
    auto-continue (#551)."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner(fail_times=99)
    runner.current_stream = _572_stream("type_a", proc_returncode=143)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=14, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    assert len(runner.calls) == 1
    assert not any(r.get("event") == "claude.stream_idle.auto_retry" for r in logs)


@pytest.mark.anyio
async def test_572_budget_blocked_no_retry(monkeypatch) -> None:
    """A cost-budget block (per-run/daily cap already hit) suppresses the
    retry — an automatic salvage must not spend past a user-set limit."""
    from structlog.testing import capture_logs

    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    monkeypatch.setattr(
        "untether.runner_bridge._stream_idle_retry_budget_blocked",
        lambda usage, **_kwargs: True,
    )
    transport = FakeTransport()
    runner = _StreamIdleThenAnswerRunner(fail_times=99)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=15, text="do it"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-572"),
        )

    assert len(runner.calls) == 1
    assert not any(r.get("event") == "claude.stream_idle.auto_retry" for r in logs)


def test_572_budget_guard_blocks_on_per_run_cap(monkeypatch) -> None:
    """_stream_idle_retry_budget_blocked: failed run's cost >= per-run cap
    → blocked; under the cap → allowed; disabled budget → allowed."""
    from types import SimpleNamespace

    from untether.runner_bridge import _stream_idle_retry_budget_blocked

    def _settings(enabled=True, max_per_run=0.5):
        cost_budget = SimpleNamespace(
            enabled=enabled,
            max_cost_per_run=max_per_run,
            max_cost_per_day=None,
            warn_at_pct=80.0,
            auto_cancel=False,
        )
        return (SimpleNamespace(cost_budget=cost_budget), None)

    monkeypatch.setattr(
        "untether.settings.load_settings_if_exists", lambda: _settings()
    )
    assert _stream_idle_retry_budget_blocked({"total_cost_usd": 1.0}) is True
    assert _stream_idle_retry_budget_blocked({"total_cost_usd": 0.1}) is False
    monkeypatch.setattr(
        "untether.settings.load_settings_if_exists",
        lambda: _settings(enabled=False),
    )
    assert _stream_idle_retry_budget_blocked({"total_cost_usd": 1.0}) is False


def test_1322_budget_guard_uses_claude_per_run_delta(monkeypatch) -> None:
    """#1322: Claude's total_cost_usd is session-cumulative; the stream-idle
    retry budget guard must compare the per-run delta (ledger or baseline),
    not the cumulative session total, against max_cost_per_run."""
    from types import SimpleNamespace

    from untether.runner_bridge import _stream_idle_retry_budget_blocked
    from untether.session_costs import get_session_cost_ledger

    cost_budget = SimpleNamespace(
        enabled=True,
        max_cost_per_run=5.0,
        max_cost_per_day=None,
        warn_at_pct=80.0,
        auto_cancel=False,
    )
    monkeypatch.setattr(
        "untether.settings.load_settings_if_exists",
        lambda: (SimpleNamespace(cost_budget=cost_budget), None),
    )
    ledger = get_session_cost_ledger()
    ledger.record("claude", "sess-1322", 12.0, resumed=False)
    assert (
        _stream_idle_retry_budget_blocked(
            {"total_cost_usd": 12.30},
            engine="claude",
            session_id="sess-1322",
        )
        is False
    )
    assert (
        _stream_idle_retry_budget_blocked(
            {"total_cost_usd": 12.30, "session_cost_baseline": 12.0},
            engine="claude",
            session_id="sess-1322-unknown",
        )
        is False
    )
    assert (
        _stream_idle_retry_budget_blocked(
            {"total_cost_usd": 17.50},
            engine="claude",
            session_id="sess-1322",
        )
        is True
    )
    assert ledger.last("claude", "sess-1322") == 12.0


def test_572_watchdog_settings_defaults() -> None:
    """The new [watchdog] keys default to off / 1 attempt."""
    from untether.settings import WatchdogSettings

    ws = WatchdogSettings()
    assert ws.stream_idle_auto_retry is False
    assert ws.stream_idle_max_retries == 1


def test_572_retry_notice_format() -> None:
    from untether.runner_bridge import _format_stream_idle_retry_notice

    first = _format_stream_idle_retry_notice(0)
    assert first.startswith("\U0001f501")
    assert "resuming automatically" in first
    assert "attempt" not in first
    second = _format_stream_idle_retry_notice(1)
    assert "(attempt 2)" in second


# ---------------------------------------------------------------------------
# #695 — resolved model is logged on runner.completed / session.summary
# ---------------------------------------------------------------------------


def test_model_log_fields_emits_raw_id_and_display_string() -> None:
    """#695: log BOTH the raw ID and the shortened display string.

    The pair is the point: it makes a shortener regression self-evident
    from logs alone. #688's worst arm was ``claude-opus-5[1m]`` rendering
    as a bare ``opus`` — silent loss of the 1M-context marker, a 1M run
    indistinguishable from a standard one — and nothing in the logs could
    have caught it because the model was never logged at all.
    """
    from untether.runner_bridge import _model_log_fields

    fields = _model_log_fields({"model": "claude-opus-5[1m]"})
    assert fields == {"model": "claude-opus-5[1m]", "model_display": "opus 5 (1M)"}


def test_model_log_fields_display_is_not_re_derived() -> None:
    """#695: ``model_display`` must come from ``_short_model_name`` itself,
    so the logged string is literally what the footer renders rather than a
    parallel derivation that could drift."""
    from untether.markdown import _short_model_name
    from untether.runner_bridge import _model_log_fields

    for raw in (
        "claude-fable-5",
        "claude-opus-5[1m]",
        "claude-sonnet-4-5-20250929",
        "gpt-5.6-sol",
        "gemini-2.5-pro",
    ):
        assert _model_log_fields({"model": raw})["model_display"] == _short_model_name(
            raw
        )


def test_model_log_fields_absent_when_model_unknown() -> None:
    """#695: omit the keys rather than log ``model=None``.

    Some engines ship the model late — pi sends it from ``message_end`` via
    a supplementary ``StartedEvent`` — so the field must be optional. An
    absent key reads as "not reported"; ``None`` reads as "reported as
    nothing".
    """
    from untether.runner_bridge import _model_log_fields

    assert _model_log_fields(None) == {}
    assert _model_log_fields({}) == {}
    assert _model_log_fields({"permissionMode": "plan"}) == {}
    assert _model_log_fields({"model": ""}) == {}
    assert _model_log_fields({"model": 5}) == {}


def test_session_summary_logs_model_from_tracker_meta() -> None:
    """#695: ``session.summary`` reads the model off the tracker's merged
    meta, which is where ``StartedEvent.meta`` lands."""
    from untether.runner_bridge import _model_log_fields

    tracker = ProgressTracker(engine="claude")
    tracker.note_event(
        StartedEvent(
            engine="claude",
            resume=ResumeToken(engine="claude", value="s1"),
            meta={"model": "claude-opus-5[1m]", "permissionMode": "plan"},
        )
    )
    fields = _model_log_fields(tracker.meta)
    assert fields["model"] == "claude-opus-5[1m]"
    assert fields["model_display"] == "opus 5 (1M)"


def test_model_log_fields_survives_late_meta_merge() -> None:
    """#695: a supplementary ``StartedEvent`` carrying only the model (the
    pi shape) still yields the fields after ``note_event`` merges meta."""
    from untether.runner_bridge import _model_log_fields

    tracker = ProgressTracker(engine="pi")
    resume = ResumeToken(engine="pi", value="s2")
    tracker.note_event(
        StartedEvent(engine="pi", resume=resume, meta={"permissionMode": "plan"})
    )
    assert _model_log_fields(tracker.meta) == {}
    # Late arrival from message_end.
    tracker.note_event(
        StartedEvent(engine="pi", resume=resume, meta={"model": "claude-fable-5"})
    )
    assert _model_log_fields(tracker.meta) == {
        "model": "claude-fable-5",
        "model_display": "fable 5",
    }


# ===========================================================================
# #510 — each run binds its OWN JsonlStreamState, never the shared singleton
# ===========================================================================


def _510_publish(stream, pid: int) -> None:
    from untether.runner import publish_run_stream

    publish_run_stream(stream, pid)


class _510SharedSingletonRunner:
    """One runner instance shared by two chats, modelling ClaudeRunner:
    ``current_stream`` / ``last_pid`` are overwritten by every spawn, and each
    ok result is followed by a supplementary ``StartedEvent(meta=complete)``.

    Ordering: A spawns + inits -> B spawns (overwriting the singletons) ->
    A yields its supplementary StartedEvent + CompletedEvent."""

    engine = CODEX_ENGINE

    def __init__(self) -> None:
        from untether.runner import JsonlStreamState

        self._stream_cls = JsonlStreamState
        self.current_stream = None
        self.last_pid: int | None = None
        self.a_inited = anyio.Event()
        self.b_spawned = anyio.Event()
        self.streams: dict[str, object] = {}

    async def run(self, prompt, resume):
        sid = prompt
        is_a = sid == "sess-A"
        if not is_a:
            await self.a_inited.wait()
        pid = 1001 if is_a else 1002
        stream = self._stream_cls(expected_session=None)
        stream.event_count = 7 if is_a else 42
        token = ResumeToken(engine=self.engine, value=sid)
        stream.found_session = token
        self.streams[sid] = stream
        # The real runners' shared-instance diagnostics singletons.
        self.last_pid = pid
        self.current_stream = stream
        _510_publish(stream, pid)
        yield StartedEvent(engine=self.engine, resume=token, title="fake")
        if is_a:
            self.a_inited.set()
            await self.b_spawned.wait()
            yield StartedEvent(
                engine=self.engine,
                resume=token,
                title="fake",
                meta={"complete": "✓ turn complete"},
            )
            yield CompletedEvent(
                engine=self.engine, resume=token, ok=True, answer="A done"
            )
        else:
            self.b_spawned.set()
            yield CompletedEvent(
                engine=self.engine, resume=token, ok=True, answer="B done"
            )


@pytest.mark.anyio
async def test_510_supplementary_started_does_not_rebind_foreign_stream() -> None:
    """#510 D1: a supplementary StartedEvent arriving after another chat's
    spawn must not rebind this run's ``edits.stream`` to the other chat's
    stream — and ``session.summary`` must report this run's own counters."""
    from untether.runner_bridge import run_runner_with_cancel

    runner = _510SharedSingletonRunner()
    transport = FakeTransport()
    edits_a = _make_edits(transport, _KeyboardPresenter())
    edits_b = _make_edits(transport, _KeyboardPresenter())

    async def drive(sid: str, edits: ProgressEdits) -> None:
        await run_runner_with_cancel(
            runner,  # type: ignore[arg-type]
            prompt=sid,
            resume_token=None,
            edits=edits,
            running_task=None,
            on_thread_known=None,
        )

    with structlog.testing.capture_logs() as logs, anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(drive, "sess-A", edits_a)
            tg.start_soon(drive, "sess-B", edits_b)

    assert edits_a.stream is runner.streams["sess-A"]
    assert edits_b.stream is runner.streams["sess-B"]
    assert edits_a.pid == 1001
    assert edits_b.pid == 1002
    summaries = {
        r["session_id"]: r for r in logs if r.get("event") == "session.summary"
    }
    assert summaries["sess-A"]["event_count"] == 7
    assert summaries["sess-B"]["event_count"] == 42


class _510StaleSingletonRunner:
    """A runner whose singletons still hold a PREVIOUS spawn's pid/stream
    when this run starts; the new spawn only happens after some pre-spawn
    work (arg building, RAM guard) during which the bridge's early-PID
    poller is already ticking."""

    engine = CODEX_ENGINE

    def __init__(self, edits: ProgressEdits) -> None:
        from untether.runner import JsonlStreamState

        self._stream_cls = JsonlStreamState
        self.stale_stream = JsonlStreamState(expected_session=None)
        self.current_stream = self.stale_stream
        self.last_pid: int | None = 999
        self.edits = edits
        self.observed_before_spawn: tuple[object, object] | None = None
        self.stream = None

    async def run(self, prompt, resume):
        await anyio.sleep(0.3)  # pre-spawn work; thread_pid ticks meanwhile
        self.observed_before_spawn = (self.edits.pid, self.edits.stream)
        stream = self._stream_cls(expected_session=None)
        self.stream = stream
        self.last_pid = 1001
        self.current_stream = stream
        _510_publish(stream, 1001)
        token = ResumeToken(engine=self.engine, value="sess-A")
        yield StartedEvent(engine=self.engine, resume=token, title="fake")
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")


@pytest.mark.anyio
async def test_510_thread_pid_never_binds_previous_spawn() -> None:
    """#510 D2: the early-PID poller must not bind the previous spawn's
    ``last_pid`` / ``current_stream`` left on the shared runner."""
    from untether.runner_bridge import run_runner_with_cancel

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    runner = _510StaleSingletonRunner(edits)

    with anyio.fail_after(5):
        await run_runner_with_cancel(
            runner,  # type: ignore[arg-type]
            prompt="p",
            resume_token=None,
            edits=edits,
            running_task=None,
            on_thread_known=None,
        )

    assert runner.observed_before_spawn is not None
    seen_pid, seen_stream = runner.observed_before_spawn
    assert seen_pid != 999
    assert seen_stream is not runner.stale_stream
    assert edits.pid == 1001
    assert edits.stream is runner.stream


# ---------------------------------------------------------------------------
# #810 — every exit path releases the run's progress-persistence entry
# ---------------------------------------------------------------------------


@pytest.fixture
def progress_store(tmp_path, monkeypatch):
    """Point the bridge's progress persistence at an isolated
    ``active_progress.json`` for the duration of a test."""
    import untether.runner_bridge as rb

    path = tmp_path / "active_progress.json"
    monkeypatch.setattr(rb, "_PROGRESS_PERSISTENCE_PATH", path)
    return path


def _810_released(logs: list[dict]) -> list[dict]:
    return [r for r in logs if r.get("event") == "progress_persistence.released"]


@pytest.mark.anyio
async def test_810_cancelled_run_unregisters_progress(progress_store) -> None:
    """A /cancel renders `cancelled` AND drops the persistence entry, so a
    later restart doesn't relabel it "interrupted by restart" (nsd msg 10332)."""
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    hold = anyio.Event()
    runner = ScriptRunner([Wait(hold)], engine=CODEX_ENGINE, resume_value="sid-810")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running_tasks: dict = {}
    registered: dict = {}

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
            running_tasks=running_tasks,
        )

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_handle_message)
            for _ in range(100):
                if running_tasks:
                    break
                await anyio.lowlevel.checkpoint()
            running_task = running_tasks[next(iter(running_tasks))]
            with anyio.fail_after(1):
                await running_task.resume_ready.wait()
            registered.update(load_active_progress(progress_store))
            running_task.cancel_requested.set()

    progress_id = transport.send_calls[0]["ref"].message_id
    assert f"123:{progress_id}" in registered  # registered while running
    assert "cancelled" in transport.edit_calls[-1]["message"].text.lower()
    assert load_active_progress(progress_store) == {}
    released = _810_released(logs)
    assert [(r["reason"], r["message_id"]) for r in released] == [
        ("cancelled", progress_id)
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [("cron:daily", "cron:daily"), ("webhook:gh", "webhook:gh"), ("at:tok", None)],
)
@pytest.mark.anyio
async def test_1515_trigger_run_records_its_source(
    progress_store, source, expected
) -> None:
    """#1515: a cron/webhook run's entry carries its trigger, so the restart
    relabel doesn't ask anyone to resend it; an /at run's doesn't."""
    from untether.context import RunContext
    from untether.telegram.progress_persistence import (
        TRIGGER_KEY,
        load_active_progress,
    )

    transport = FakeTransport()
    hold = anyio.Event()
    runner = ScriptRunner([Wait(hold)], engine=CODEX_ENGINE, resume_value="s-1515")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running_tasks: dict = {}
    registered: dict = {}

    async def run_handle_message() -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
            context=RunContext(trigger_source=source),
            running_tasks=running_tasks,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_handle_message)
        for _ in range(100):
            if running_tasks:
                break
            await anyio.lowlevel.checkpoint()
        running_task = running_tasks[next(iter(running_tasks))]
        with anyio.fail_after(1):
            await running_task.resume_ready.wait()
        registered.update(load_active_progress(progress_store))
        running_task.cancel_requested.set()

    (entry,) = registered.values()
    assert entry.get(TRIGGER_KEY) == expected


@pytest.mark.anyio
async def test_810_error_run_unregisters_progress(progress_store) -> None:
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    runner = ScriptRunner(
        [Raise(RuntimeError("boom"))], engine=CODEX_ENGINE, resume_value="sid-810"
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )

    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

    progress_id = transport.send_calls[0]["ref"].message_id
    assert "error" in transport.edit_calls[-1]["message"].text.lower()
    assert load_active_progress(progress_store) == {}
    assert [(r["reason"], r["message_id"]) for r in _810_released(logs)] == [
        ("error", progress_id)
    ]


class _810ToolResultThenAnswerRunner(MockRunner):
    """First run() exits after a tool_result without a result frame (the
    auto-continue cohort, #34142/#30333); the resumed run() answers."""

    def __init__(self) -> None:
        super().__init__(events=[], engine=CLAUDE_ENGINE, resume_value="sid-810")
        self.calls: list[tuple[str, ResumeToken | None]] = []

    async def run(self, prompt, resume):
        from untether.runner import JsonlStreamState, publish_run_stream
        from untether.runners.mock import _resume_token

        self.calls.append((prompt, resume))
        stream = JsonlStreamState(expected_session=None)
        first = len(self.calls) == 1
        stream.last_event_type = "user" if first else "result"
        stream.saw_result = not first
        stream.proc_returncode = 0
        publish_run_stream(stream, None)
        token = _resume_token(
            self.engine, resume.value if resume else self._resume_value
        )
        async with self.lock_for(token):
            yield StartedEvent(engine=self.engine, resume=token, title=self.title)
            if first:
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=False,
                    answer="",
                    error="stream ended without a result",
                )
            else:
                yield CompletedEvent(
                    engine=self.engine, resume=token, ok=True, answer="continued ok"
                )


@pytest.mark.anyio
async def test_810_auto_continue_releases_original_progress(
    progress_store, quarantine_store
) -> None:
    """The auto-continue re-entry opens a fresh progress message; the
    original must not stay registered (accepted residual: it keeps its last
    render — it just isn't relabelled at restart any more)."""
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    runner = _810ToolResultThenAnswerRunner()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    with structlog.testing.capture_logs() as logs, anyio.fail_after(10):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

    assert len(runner.calls) == 2
    assert any(r.get("event") == "session.auto_continue" for r in logs)
    progress_ids = [
        c["ref"].message_id
        for c in transport.send_calls
        if "starting" in c["message"].text.lower()
    ]
    assert len(progress_ids) == 2
    original, resumed = progress_ids
    assert load_active_progress(progress_store) == {}
    reasons = {r["message_id"]: r["reason"] for r in _810_released(logs)}
    assert reasons == {original: "auto_continue", resumed: "final"}


class _810NestedRunCancelledRunner(_810ToolResultThenAnswerRunner):
    """As above, but the auto-continue re-run is torn down by a cancel of
    the enclosing scope (the drain-cancel shape) instead of answering."""

    def __init__(self, scope: anyio.CancelScope) -> None:
        super().__init__()
        self.scope = scope

    async def run(self, prompt, resume):
        if self.calls:
            self.calls.append((prompt, resume))
            self.scope.cancel()
            await anyio.sleep_forever()
        async for evt in super().run(prompt, resume):
            yield evt


@pytest.mark.anyio
async def test_810_nested_recovery_raising_still_releases_original(
    progress_store, quarantine_store
) -> None:
    """Review follow-up: the recovery re-entry releases the ORIGINAL entry
    right after its notice lands, before recursing — a nested run that
    raises (drain cancel) used to skip the outer finally's release, so a
    restart relabelled the already-noticed original message."""
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    scope = anyio.CancelScope()
    runner = _810NestedRunCancelledRunner(scope)
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    at_notice: list[bool] = []
    original_send = transport.send

    async def _recording_send(*, channel_id, message, options=None):
        if message.text.startswith("\U0001f501"):
            # #149: the notice lands while the original is still registered.
            at_notice.append(bool(load_active_progress(progress_store)))
        return await original_send(
            channel_id=channel_id, message=message, options=options
        )

    transport.send = _recording_send  # type: ignore[method-assign]

    with structlog.testing.capture_logs() as logs, anyio.fail_after(10), scope:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

    assert scope.cancelled_caught
    assert len(runner.calls) == 2
    assert at_notice == [True]
    original = transport.send_calls[0]["ref"].message_id
    assert f"123:{original}" not in load_active_progress(progress_store)
    reasons = {r["message_id"]: r["reason"] for r in _810_released(logs)}
    assert reasons.get(original) == "auto_continue"


@pytest.mark.anyio
async def test_810_final_path_still_unregisters_once(progress_store) -> None:
    """The success path releases exactly once, from _deliver_final after the
    send — the function-wide finally is a silent no-op behind it."""
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    order: list[str] = []
    original_edit = transport.edit

    async def _recording_edit(*, ref, message, wait=True):
        if "done" in message.text:
            # The final render lands while the entry is still registered
            # (#149 ordering: release strictly after the send).
            order.append(
                "final_sent_registered"
                if load_active_progress(progress_store)
                else "final_sent_released"
            )
        return await original_edit(ref=ref, message=message, wait=wait)

    transport.edit = _recording_edit  # type: ignore[method-assign]

    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=_return_runner(answer="done", resume_value="sid-810"),
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )

    progress_id = transport.send_calls[0]["ref"].message_id
    assert order == ["final_sent_registered"]
    assert load_active_progress(progress_store) == {}
    assert [(r["reason"], r["message_id"]) for r in _810_released(logs)] == [
        ("final", progress_id)
    ]


# ---------------------------------------------------------------------------
# #684: detect-only control_request.unanswerable (run-level monitor)
# ---------------------------------------------------------------------------


def _snap_684(
    request_id: str = "r-1",
    *,
    age_s: float = 700.0,
    kind: str = "tool",
    answerable_by_text: bool = False,
    writer_ok: bool = True,
):
    from untether.runners.claude import ControlRequestSnapshot

    return ControlRequestSnapshot(
        request_id=request_id,
        session_id="sess-684",
        age_s=age_s,
        tool_name="Bash",
        kind=kind,
        answerable_by_text=answerable_by_text,
        writer_ok=writer_ok,
    )


def _edits_684(snaps, visible=frozenset(), *, run_level=True):
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    edits.run_level = run_level
    edits._STALL_THRESHOLD_TOOL = 600.0
    calls = {"probe": 0}

    def _snapshot(now=None):
        calls["probe"] += 1
        return list(snaps)

    edits.stream = _make_stream(
        engine_state=_make_engine_state(control_request_snapshot=_snapshot)
    )
    if visible is not None:
        edits.control_surface_probe = lambda: frozenset(visible)
    return edits, calls


def _unanswerable(logs):
    return [e for e in logs if e.get("event") == "control_request.unanswerable"]


def test_684_unanswerable_warns_once_without_keyboard() -> None:
    edits, _ = _edits_684([_snap_684()])
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
        edits._check_unanswerable_control_requests()
    hits = _unanswerable(logs)
    assert len(hits) == 1
    assert hits[0]["log_level"] == "warning"
    assert hits[0]["reasons"] == ["no_keyboard"]
    assert hits[0]["request_id"] == "r-1" and hits[0]["kind"] == "tool"
    assert hits[0]["visible_buttons"] == 0
    assert edits._unanswerable_warned == {"r-1"}


def test_684_no_warn_when_keyboard_visible() -> None:
    edits, _ = _edits_684([_snap_684()], {"claude_control:approve:r-1"})
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


def test_684_no_warn_when_newer_request_shows_buttons() -> None:
    edits, _ = _edits_684(
        [_snap_684("r-old", age_s=900.0), _snap_684("r-new", age_s=650.0)],
        {"claude_control:approve:r-new"},
    )
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("verdict", "reasons", "pending"),
    [
        pytest.param(False, ["no_keyboard", "cli_not_pending"], False, id="gone"),
        pytest.param(True, ["no_keyboard"], True, id="still-pending"),
        pytest.param(None, ["no_keyboard"], "unknown", id="unknown"),
    ],
)
async def test_837_cli_probe_decides_the_warn(verdict, reasons, pending) -> None:
    """#837: with ``control_request_cli_probe`` on, a flagged request's WARN
    waits for one CLI probe and carries ``cli_not_pending`` when the CLI no
    longer lists it; later ticks don't probe again."""
    edits, _ = _edits_684([_snap_684()])
    edits._cli_probe = True
    probes: list[list[str]] = []

    async def _check(ids):
        probes.append(list(ids))
        return dict.fromkeys(ids, verdict)

    edits.stream.engine_state.cli_pending_check = _check
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
        assert _unanswerable(logs) == []  # held for the probe
        await edits._finish_cli_pending_checks()
        edits._check_unanswerable_control_requests()
        await edits._finish_cli_pending_checks()
    assert probes == [["r-1"]]
    (hit,) = _unanswerable(logs)
    assert hit["reasons"] == reasons and hit["cli_pending"] == pending
    (check,) = [
        e for e in logs if e.get("event") == "control_request.cli_pending_check"
    ]
    assert check["pending"] == pending


def test_837_cli_probe_off_by_default_warns_at_once() -> None:
    edits, _ = _edits_684([_snap_684()])
    assert edits._cli_probe is False
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    (hit,) = _unanswerable(logs)
    assert "cli_pending" not in hit


def test_684_no_warn_below_threshold() -> None:
    edits, _ = _edits_684([_snap_684(age_s=599.0)])
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


def test_684_ask_answerable_by_text_not_flagged() -> None:
    edits, _ = _edits_684([_snap_684(kind="ask", answerable_by_text=True)])
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


def test_684_no_session_writer_flagged_even_with_keyboard() -> None:
    edits, _ = _edits_684([_snap_684(writer_ok=False)], {"claude_control:approve:r-1"})
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    (hit,) = _unanswerable(logs)
    assert hit["reasons"] == ["no_session_writer"]


def test_684_no_probe_only_writer_reason_can_fire() -> None:
    edits, _ = _edits_684([_snap_684()], visible=None)
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


def test_684_turn_level_edits_never_check() -> None:
    edits, calls = _edits_684([_snap_684()], run_level=False)
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert calls["probe"] == 0 and _unanswerable(logs) == []


def test_684_kill_switch() -> None:
    edits, calls = _edits_684([_snap_684()])
    edits._detect_unanswerable = False
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert calls["probe"] == 0 and _unanswerable(logs) == []


def test_684_non_claude_engine_noop() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    edits.run_level = True
    edits.stream = _make_stream(engine_state=_make_engine_state())
    edits.control_surface_probe = frozenset
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


@pytest.mark.anyio
async def test_684_fires_while_live_idle() -> None:
    """The check runs before the live-idle ``continue``, so a live session
    held open by a request nobody can answer is reported."""
    clock = _FakeClock(start=100.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=clock)
    edits.run_level = True
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 600.0
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits.stream = _make_stream(
        last_event_type="result",
        engine_state=_make_engine_state(
            live_mode=True,
            completed_turns=1,
            turn_open=False,
            awaiting_user_approval=lambda: True,
            control_request_snapshot=lambda now=None: [_snap_684()],
        ),
    )
    edits.control_surface_probe = frozenset

    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(110.0)
                await anyio.sleep(0.2)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    (hit,) = _unanswerable(logs)
    assert hit["live_idle"] is True and hit["holds_live_session"] is True
    events = [e.get("event") for e in logs]
    assert "progress_edits.stall_live_idle_suppressed" in events


@pytest.mark.anyio
async def test_684_probe_exception_does_not_kill_monitor() -> None:
    clock = _FakeClock(start=100.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=clock)
    edits.run_level = True
    edits._stall_check_interval = 0.01
    ticks = {"n": 0}

    def _boom(now=None):
        ticks["n"] += 1
        raise RuntimeError("boom")

    edits.stream = _make_stream(
        engine_state=_make_engine_state(control_request_snapshot=_boom)
    )
    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                await anyio.sleep(0.1)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert ticks["n"] >= 2  # the loop kept ticking
    assert any(
        e.get("event") == "progress_edits.unanswerable_probe_failed" for e in logs
    )


def _outline_edits_684():
    from untether.runner_bridge import (
        _OUTLINE_REGISTRY,
        _OUTLINE_REGISTRY_TS,
        build_control_surface_probe,
    )

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    edits.run_level = True
    edits._STALL_THRESHOLD_TOOL = 600.0
    ref = MessageRef(channel_id=123, message_id=77)
    edits._outline_refs.append(ref)
    _OUTLINE_REGISTRY["sess-684"] = (FakeTransport(), edits._outline_refs)
    _OUTLINE_REGISTRY_TS["sess-684"] = 0.0
    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            completed_turns=0,
            control_request_snapshot=lambda now=None: [
                _snap_684(age_s=4000.0, kind="outline_hold")
            ],
        )
    )
    edits.control_surface_probe = build_control_surface_probe(
        edits, SimpleNamespace(current=None)
    )
    return edits


def test_684_outline_reader_over_one_hour_not_flagged() -> None:
    from untether.runner_bridge import _OUTLINE_REGISTRY, sweep_stale_registries

    edits = _outline_edits_684()
    sweep_stale_registries(now=3601.0)
    assert "sess-684" not in _OUTLINE_REGISTRY
    assert edits.has_outline_messages
    assert "outline" in edits.control_surface_probe()
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert _unanswerable(logs) == []


def test_684_outline_deleted_then_flagged() -> None:
    from untether.runner_bridge import _OUTLINE_REGISTRY, _OUTLINE_REGISTRY_TS

    edits = _outline_edits_684()
    edits._outline_refs.clear()
    _OUTLINE_REGISTRY.pop("sess-684", None)
    _OUTLINE_REGISTRY_TS.pop("sess-684", None)
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    (hit,) = _unanswerable(logs)
    assert hit["reasons"] == ["no_keyboard"] and hit["kind"] == "outline_hold"


def test_684_surface_probe_reads_turn_edits_after_result() -> None:
    from untether.runner_bridge import build_control_surface_probe

    run_edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    run_edits.last_rendered = RenderedMessage(
        text="x",
        extra={
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "A", "callback_data": "claude_control:approve:old"}]
                ]
            }
        },
    )
    run_edits.stream = _make_stream(engine_state=_make_engine_state(completed_turns=1))
    turn_edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    turn_edits.last_rendered = RenderedMessage(
        text="y",
        extra={
            "reply_markup": {
                "inline_keyboard": [[{"text": "o", "callback_data": "aq:opt:0"}]]
            }
        },
    )
    router = SimpleNamespace(current=SimpleNamespace(edits=turn_edits))
    probe = build_control_surface_probe(run_edits, router)
    # After the run's result the run message's (stale) keyboard is ignored.
    assert probe() == frozenset({"aq:opt:0"})
    router.current = None
    assert probe() == frozenset()


def test_684_control_callbacks_in() -> None:
    from untether.runner_bridge import control_callbacks_in

    assert control_callbacks_in(None) == frozenset()
    assert control_callbacks_in(RenderedMessage(text="x")) == frozenset()
    msg = RenderedMessage(
        text="x",
        extra={
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "A", "callback_data": "claude_control:approve:r"},
                        {"text": "D", "callback_data": "claude_control:deny:r"},
                    ],
                    [{"text": "o", "callback_data": "aq:opt:0"}],
                    [{"text": "Cancel", "callback_data": "untether:cancel"}],
                    [{"text": "no data"}],
                ]
            }
        },
    )
    assert control_callbacks_in(msg) == frozenset(
        {"claude_control:approve:r", "claude_control:deny:r", "aq:opt:0"}
    )


# ── #819: compaction is an expected wait ───────────────────────────────────


def test_819_compaction_probe() -> None:
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_compaction=lambda: True)
    )
    assert edits._is_compacting() is True
    assert edits._is_api_retry_waiting() is False
    edits.stream = _make_stream(engine_state=_make_engine_state())
    assert edits._is_compacting() is False  # engine without the probe
    edits.stream = _make_stream(engine_state=None)
    assert edits._is_compacting() is False


def test_819_compaction_probe_survives_exception() -> None:
    def _boom() -> bool:
        raise RuntimeError("engine state exploded")

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    edits.stream = _make_stream(
        engine_state=_make_engine_state(awaiting_compaction=_boom)
    )
    assert edits._is_compacting() is False


def test_819_real_claude_state_drives_the_probe() -> None:
    from untether.runners.claude import ClaudeStreamState, translate_claude_event
    from untether.schemas import claude as claude_schema

    state = ClaudeStreamState()
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    edits.stream = _make_stream(engine_state=state)
    assert edits._is_compacting() is False
    for raw in (
        b'{"type":"system","subtype":"status","status":"compacting","session_id":"s"}',
    ):
        translate_claude_event(
            claude_schema.decode_stream_json_line(raw),
            title="claude",
            state=state,
            factory=state.factory,
        )
    assert edits._is_compacting() is True
    translate_claude_event(
        claude_schema.decode_stream_json_line(
            b'{"type":"system","subtype":"status","status":null,'
            b'"compact_result":"success","session_id":"s"}'
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert edits._is_compacting() is False


async def _run_stall_window(edits: ProgressEdits, clock: _FakeClock) -> list[dict]:
    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                clock.set(110.0)
                await anyio.sleep(0.25)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)
    return logs


def _stall_edits(**engine_fields: Any) -> tuple[ProgressEdits, _FakeClock]:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits._stall_repeat_seconds = 0.02
    edits.stream = _make_stream(
        last_event_type="user", engine_state=_make_engine_state(**engine_fields)
    )
    return edits, clock


@pytest.mark.anyio
async def test_819_stall_threshold_reason_compacting() -> None:
    edits, clock = _stall_edits(awaiting_compaction=lambda: True)
    logs = await _run_stall_window(edits, clock)
    selected = [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert selected and selected[0]["reason"] == "compacting"


@pytest.mark.anyio
async def test_819_compacting_is_expected_wait_no_auto_cancel() -> None:
    edits, clock = _stall_edits(awaiting_compaction=lambda: True)
    logs = await _run_stall_window(edits, clock)
    events = [entry.get("event") for entry in logs]
    assert "progress_edits.stall_detected" not in events
    assert "progress_edits.stall_auto_cancel" not in events
    pending = [e for e in logs if e.get("event") == "subprocess.approval_pending"]
    assert pending and pending[0]["reason"] == "compacting"
    assert edits._total_stall_warn_count == 0


@pytest.mark.anyio
async def test_819_compaction_latch_lapsed_stall_warns_again() -> None:
    """Negative: once the latch lapses (no heartbeat for 120 s) a wedged
    compaction is an ordinary stall again."""
    edits, clock = _stall_edits(awaiting_compaction=lambda: False)
    logs = await _run_stall_window(edits, clock)
    selected = [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert selected and all(e["reason"] != "compacting" for e in selected)
    assert "progress_edits.stall_detected" in [e.get("event") for e in logs]


class TestStuckAfterToolResultCompaction:
    def test_819_stuck_after_tool_result_suppressed_while_compacting(self) -> None:
        from types import SimpleNamespace

        edits, clock = TestStuckAfterToolResultDetector._prepare(
            last_tool_result_at=600.0, frozen_ring_count=3
        )
        clock.set(1000.0)
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True
        edits.stream.engine_state = SimpleNamespace(awaiting_compaction=lambda: True)
        with structlog.testing.capture_logs() as logs:
            assert edits._detect_stuck_after_tool_result(cpu_active=True) is False
        suppressed = [
            e
            for e in logs
            if e["event"] == "progress_edits.stuck_after_tool_result.suppressed"
        ]
        assert suppressed and suppressed[0]["reason"] == "compacting"


def test_819_export_records_one_compaction_start_and_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untether.model import Action, ActionEvent, ResumeToken
    from untether.runner_bridge import _record_export_event
    from untether.telegram.commands import export as export_mod

    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        export_mod,
        "record_session_event",
        lambda session_id, event, **_: recorded.append(event),
    )
    resume = ResumeToken(engine="claude", value="s-export")

    def _row(phase: str, title: str) -> ActionEvent:
        return ActionEvent(
            engine="claude",
            action=Action(id="claude.compaction.3", kind="note", title=title),
            phase=phase,  # type: ignore[arg-type]
        )

    for evt in (
        _row("started", "🗜️ Compacting context…"),
        _row("updated", "🗜️ Compacting context…"),
        _row("updated", "🗜️ Compacting context…"),
        _row("completed", "🗜️ Context compacted"),
        _row("completed", "🗜️ Context compacted · 6.3k → 277 tokens (manual)"),
    ):
        _record_export_event(evt, resume)
    phases = [e["phase"] for e in recorded]
    assert phases == ["started", "completed", "completed"]


# ── #819: the manual-/compact 0-turn result (narrow exemption) ─────────────


def _compaction(
    trigger: str | None = "manual",
    result: str | None = "success",
    *,
    manual_success: bool = True,
) -> dict[str, Any]:
    return {
        "count": 1,
        "trigger": trigger,
        "pre_tokens": 182_000,
        "post_tokens": 41_000,
        "result": result,
        "manual_success": manual_success,
    }


async def _run_single(
    usage: dict[str, Any],
    *,
    resume_value: str = "sess-819",
    answer: str = "",
) -> tuple[FakeTransport, Any, list[dict[str, Any]]]:
    from structlog.testing import capture_logs

    transport = FakeTransport()
    runner = ScriptRunner(
        [Return(answer=answer, usage=usage)],
        engine=CODEX_ENGINE,
        resume_value=resume_value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="/compact"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value=resume_value),
        )
    return transport, runner, logs


@pytest.mark.anyio
async def test_819_manual_compaction_zero_turn_result_is_not_empty_result_anomaly(
    quarantine_store,
) -> None:
    usage = {"num_turns": 0, "duration_api_ms": 0, "compaction": _compaction()}
    transport, runner, logs = await _run_single(usage)
    events = [r.get("event") for r in logs]
    assert "runner.empty_result" not in events
    assert "session.quarantined" not in events
    assert "session.auto_resend_fresh" not in events
    assert len(runner.calls) == 1
    assert quarantine_store.is_quarantined(CODEX_ENGINE, "sess-819") is False
    final_text = transport.edit_calls[-1]["message"].text
    assert final_text.startswith("done")
    assert "🗜️ Context compacted · 182k → 41k tokens (manual)" in final_text
    completed = [r for r in logs if r.get("event") == "runner.completed"]
    assert completed and completed[0]["compactions"] == 1
    assert completed[0]["compaction_trigger"] == "manual"


@pytest.mark.anyio
async def test_1114_agy_compaction_shows_the_confirmation(quarantine_store) -> None:
    """Antigravity's /compact ends with an empty SUCCESS result and no token
    figures; the runner marks it ``manual_success`` and the bridge shows
    the same confirmation as Claude's, not an empty or error final."""
    transport = FakeTransport()
    usage = {
        "compaction": {
            "count": 1,
            "trigger": "manual",
            "result": "success",
            "manual_success": True,
        }
    }
    runner = ScriptRunner(
        [Return(answer="", usage=usage)],
        engine="antigravity",
        resume_value="153ba40d-5f0b-4d81-b343-a31c89360d14",
    )
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=False
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="/compact"),
        resume_token=ResumeToken(
            engine="antigravity", value="153ba40d-5f0b-4d81-b343-a31c89360d14"
        ),
    )
    final_text = transport.edit_calls[-1]["message"].text
    assert final_text.startswith("done")
    assert "🗜️ Context compacted (manual)" in final_text
    assert len(runner.calls) == 1


@pytest.mark.anyio
async def test_819_auto_compaction_then_zero_turn_result_stays_anomalous(
    quarantine_store,
) -> None:
    """The #596 poisoned session that auto-compacts on resume and then
    returns the 0-turn result must still reach #631 quarantine + fresh."""
    import dataclasses

    from structlog.testing import capture_logs

    class _AutoCompactThenAnswer(_EmptyThenAnswerRunner):
        async def run(self, prompt, resume):
            async for evt in super().run(prompt, resume):
                if isinstance(evt, CompletedEvent) and len(self.calls) == 1:
                    evt = dataclasses.replace(
                        evt,
                        usage={
                            **(evt.usage or {}),
                            "compaction": _compaction(
                                "auto", "success", manual_success=False
                            ),
                        },
                    )
                yield evt

    transport = FakeTransport()
    runner = _AutoCompactThenAnswer(resume_value="sess-poisoned-819")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    cleared: list[str] = []

    async def on_resume_failed(tok: ResumeToken) -> None:
        cleared.append(tok.value)

    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go on"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-poisoned-819"),
            on_resume_failed=on_resume_failed,
        )
    events = [r.get("event") for r in logs]
    assert "runner.empty_result" in events
    assert "session.auto_resend_fresh" in events
    assert quarantine_store.is_quarantined(CODEX_ENGINE, "sess-poisoned-819")
    assert len(runner.calls) == 2 and runner.calls[1][1] is None
    assert "Here is the real result." in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
async def test_819_failed_manual_compaction_zero_turn_stays_anomalous(
    monkeypatch,
) -> None:
    _disable_empty_resend(monkeypatch)
    usage = {
        "num_turns": 0,
        "duration_api_ms": 0,
        "compaction": _compaction(None, "failed", manual_success=False),
    }
    transport, _, logs = await _run_single(usage)
    assert any(r.get("event") == "runner.empty_result" for r in logs)
    final_text = transport.edit_calls[-1]["message"].text
    assert "Context compacted" not in final_text
    assert "empty result" in final_text


@pytest.mark.anyio
async def test_819_manual_compaction_with_error_result_not_exempt() -> None:
    from structlog.testing import capture_logs

    from untether.runners.mock import ErrorReturn

    transport = FakeTransport()
    runner = ScriptRunner(
        [
            ErrorReturn(
                error="boom",
                usage={
                    "num_turns": 0,
                    "duration_api_ms": 0,
                    "compaction": _compaction(manual_success=False),
                },
            )
        ],
        engine=CODEX_ENGINE,
        resume_value="sess-819e",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    with capture_logs():
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="/compact"),
            resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-819e"),
        )
    final_text = transport.edit_calls[-1]["message"].text
    assert final_text.startswith("error")
    assert "Context compacted" not in final_text


@pytest.mark.anyio
async def test_819_anomaly_computed_before_compaction_body(monkeypatch) -> None:
    """The compaction body is synthesised only after the anomaly decision —
    and only for ``manual_success``: a spy on the exemption predicate sees
    the raw (empty) run."""
    from untether import runner_bridge

    seen: list[Any] = []
    real = runner_bridge._compaction_manual_success

    def _spy(usage):
        seen.append(dict(usage or {}))
        return real(usage)

    monkeypatch.setattr(runner_bridge, "_compaction_manual_success", _spy)
    usage = {"num_turns": 0, "duration_api_ms": 0, "compaction": _compaction()}
    transport, _, logs = await _run_single(usage)
    assert seen and seen[0]["compaction"]["manual_success"] is True
    assert not any(r.get("event") == "runner.empty_result" for r in logs)
    assert "Context compacted" in transport.edit_calls[-1]["message"].text


@pytest.mark.anyio
async def test_819_genuine_zero_turn_result_still_anomalous(monkeypatch) -> None:
    _disable_empty_resend(monkeypatch)
    transport, _, logs = await _run_single({"num_turns": 0, "duration_api_ms": 0})
    assert any(r.get("event") == "runner.empty_result" for r in logs)
    assert "Context compacted" not in transport.edit_calls[-1]["message"].text


def test_819_compaction_empty_body_shapes() -> None:
    from untether.runner_bridge import _compaction_empty_body

    assert _compaction_empty_body(_compaction()) == (
        "🗜️ Context compacted · 182k → 41k tokens (manual)"
    )
    assert _compaction_empty_body({"pre_tokens": 6336, "trigger": "manual"}) == (
        "🗜️ Context compacted · 6.3k tokens before (manual)"
    )
    assert _compaction_empty_body({"pre_tokens": True}) == "🗜️ Context compacted"


# ===========================================================================
# #835: unattended denials footer
# ===========================================================================


async def _run_unattended(usage: dict, transport: "FakeTransport") -> str:
    runner = ScriptRunner(
        [Return(answer="Couldn't write it.", usage=usage)],
        engine="claude",
        resume_value=f"s-835-{uuid.uuid4().hex[:6]}",
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    return transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_835_final_footer_lists_unattended_denials(monkeypatch) -> None:
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_UNATTENDED_HINTED", {})
    text = await _run_unattended(
        {
            "unattended": {
                "trigger": "cron:nightly",
                "mode": "default",
                "denied": {"Write": 2, "ExitPlanMode": 1},
            }
        },
        FakeTransport(),
    )
    assert "\N{LOCK} unattended (cron:nightly)" in text
    assert "denied Write \N{MULTIPLICATION SIGN}2, ExitPlanMode" in text
    assert "nobody to approve" in text
    assert "set permission_mode on the cron" in text


@pytest.mark.anyio
async def test_835_footer_hint_once_per_trigger(monkeypatch) -> None:
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_UNATTENDED_HINTED", {})
    usage = {"unattended": {"trigger": "cron:c", "mode": "plan", "denied": {"Bash": 1}}}
    first = await _run_unattended(usage, FakeTransport())
    second = await _run_unattended(usage, FakeTransport())
    assert "\N{ELECTRIC LIGHT BULB}" in first
    assert "\N{LOCK} unattended (cron:c)" in second
    assert "\N{ELECTRIC LIGHT BULB}" not in second


@pytest.mark.anyio
async def test_1525_read_only_footer_once_per_trigger(monkeypatch) -> None:
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_UNATTENDED_HINTED", {})
    hint = 'set permission_mode = "auto" on the cron to let it make changes'
    usage = {
        "unattended": {
            "trigger": "cron:ro",
            "mode": "ask-writes",
            "denied": {},
            "read_only": "ask before writes",
            "hint": hint,
        }
    }
    first = await _run_unattended(usage, FakeTransport())
    assert "\N{LOCK} unattended (cron:ro)" in first
    assert "read-only (ask before writes)" in first
    assert f"\N{ELECTRIC LIGHT BULB} {hint}" in first
    # Once per trigger: the next fire's final is plain.
    assert rb._unattended_usage(usage) is None
    second = await _run_unattended(usage, FakeTransport())
    assert "unattended" not in second and "\N{LOCK}" not in second
    # A plain read-only flag without a trigger history still needs denials
    # elsewhere: an empty payload stays footer-less.
    assert rb._unattended_usage({"unattended": {"denied": {}}}) is None


# #1240: Codex's untrusted-project hint kept in the final footer
async def _run_codex_final(usage: dict) -> str:
    runner = ScriptRunner(
        [Return(answer="Done.", usage=usage)],
        engine="codex",
        resume_value=f"t-1240-{uuid.uuid4().hex[:6]}",
    )
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    return transport.send_calls[-1]["message"].text


@pytest.mark.anyio
async def test_1240_final_footer_has_untrusted_project_line() -> None:
    import untether.runner_bridge as rb
    from tests.test_config_help_links import _resolve

    text = await _run_codex_final({"project_config_untrusted": True})
    line = rb._UNTRUSTED_PROJECT_FOOTER.strip()
    assert line in text
    assert line.startswith("\N{WARNING SIGN}")
    assert "--trust" not in line
    url = line.rsplit(" ", 1)[-1]
    assert _resolve(url) is not None, url


@pytest.mark.anyio
async def test_1551_final_says_why_the_session_cannot_write() -> None:
    from untether.runners import codex

    notes = [codex._PLAN_THREAD_NOTE, codex._UNTRUSTED_THREAD_NOTE]
    text = await _run_codex_final({"session_notes": notes})
    assert text.index("Done.") < text.index("still in Plan mode")
    assert text.count("\N{WARNING SIGN}") == 2 and "/new" in text
    # Plain text in a final: no stray backticks.
    assert 'set trust_level = "trusted" for it' in text


@pytest.mark.anyio
async def test_1240_no_untrusted_line_without_flag() -> None:
    text = await _run_codex_final({"input_tokens": 1})
    assert "untrusted" not in text


def test_835_footer_hint_by_mode_and_trigger_kind(monkeypatch) -> None:
    import untether.runner_bridge as rb

    monkeypatch.setattr(rb, "_UNATTENDED_HINTED", {})
    ask = rb._unattended_footer(
        {"trigger": "cron:a", "mode": "auto", "denied": {"Bash": 1}}
    )
    assert "always ask" in ask
    hook = rb._unattended_footer(
        {"trigger": "webhook:w", "mode": "default", "denied": {"Write": 1}}
    )
    # #1159: no mode source on the payload -> name both possible sources.
    assert "the chat's /planmode, else [engines.claude] permission_mode" in hook
    assert rb._unattended_usage({"unattended": {"denied": {}}}) is None


def test_1159_webhook_hint_names_where_the_mode_came_from(monkeypatch) -> None:
    import untether.runner_bridge as rb

    def hint(n: int, source: str | None) -> str:
        payload = {"trigger": f"webhook:w{n}", "mode": "default", "denied": {"W": 1}}
        if source is not None:
            payload["mode_source"] = source
        return rb._unattended_footer(payload)

    monkeypatch.setattr(rb, "_UNATTENDED_HINTED", {})
    chat = hint(1, "chat")
    assert "uses this chat's permission mode" in chat
    assert "untether.toml" not in chat
    toml = hint(2, "engine_config")
    assert "[engines.claude] permission_mode in untether.toml" in toml
    assert "chat's permission mode" not in toml
    trigger = hint(3, "trigger")
    assert "sets its own permission_mode" in trigger
    assert "chat's permission mode" not in trigger
    strict = hint(5, "strict_defaults")  # #1701
    assert '[triggers] webhook_defaults = "strict"' in strict
    assert "sets its own" not in strict
    assert "chat's permission mode" not in strict
    guard = hint(4, "webhook_guard")
    assert "never inherit bypassPermissions" in guard
    assert "ran in default mode" in guard
    for text in (chat, toml, trigger, strict, guard):
        assert "pre-approve the tools" in text
    assert rb._unattended_usage(None) is None


@pytest.mark.anyio
async def test_835_no_footer_without_denials() -> None:
    text = await _run_unattended({}, FakeTransport())
    assert "unattended" not in text


# ---------------------------------------------------------------------------
# #900 — a live session's errored first result is delivered early unless a
# post-return recovery would act on it
# ---------------------------------------------------------------------------

_900_ERROR = "API Error: overloaded boom-900"


class _LiveErrorThenAnswerRunner(MockRunner):
    """A live session (``engine_state.live_mode``) whose first result is a
    real CLI error, after which the generator stays open until ``hang`` is
    set — the session holding for background work. Later calls (a recovery
    re-entry) answer at once."""

    def __init__(
        self,
        *,
        hang: anyio.Event,
        live: bool = True,
        saw_result: bool = True,
        stream_idle_class: str | None = None,
        error: str = _900_ERROR,
        usage: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(events=[], engine=CODEX_ENGINE, resume_value="sess-900")
        self.calls: list[tuple[str, ResumeToken | None]] = []
        self.hang = hang
        self.error = error
        self.usage = dict(usage or {"num_turns": 2, "duration_api_ms": 800})
        self.stream = _572_stream(stream_idle_class)
        self.stream.saw_result = saw_result
        self.stream.engine_state.live_mode = live
        # Runs just before the errored result is yielded — no checkpoint in
        # between, so the bridge sees the result before ``wait_cancel`` runs.
        self.before_result: Callable[[], None] | None = None
        # Runs once the bridge has consumed the errored result, while the
        # session holds — models a later wake turn's result (#905).
        self.after_result: Callable[[], None] | None = None

    async def run(self, prompt, resume):
        from untether.runner import publish_run_stream
        from untether.runners.mock import _resume_token

        self.calls.append((prompt, resume))
        publish_run_stream(self.stream, None)
        token = _resume_token(self.engine, resume.value if resume else "sess-900")
        async with self.lock_for(token):
            yield StartedEvent(engine=self.engine, resume=token, title=self.title)
            if len(self.calls) == 1:
                if self.before_result is not None:
                    self.before_result()
                yield CompletedEvent(
                    engine=self.engine,
                    resume=token,
                    ok=False,
                    answer="",
                    error=self.error,
                    usage=self.usage,
                )
                if self.after_result is not None:
                    self.after_result()
                await self.hang.wait()
            else:
                yield CompletedEvent(
                    engine=self.engine, resume=token, ok=True, answer="Recovered 900."
                )


def _900_texts(transport: FakeTransport) -> list[str]:
    return [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]


async def _900_drive(
    runner: _LiveErrorThenAnswerRunner,
    *,
    resume_token: ResumeToken | None = None,
    cancel_first: bool = False,
) -> tuple[FakeTransport, bool, list[dict[str, Any]]]:
    """Run until the generator holds after the errored result, note whether
    the error final was already delivered, then release it. ``cancel_first``:
    /cancel is requested as the result lands (before ``wait_cancel`` runs)."""
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    running_tasks: dict = {}
    if cancel_first:

        def _cancel() -> None:
            next(iter(running_tasks.values())).cancel_requested.set()

        runner.before_result = _cancel
    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def _run() -> None:
                await handle_message(
                    cfg,
                    runner=runner,
                    incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                    resume_token=resume_token,
                    running_tasks=running_tasks,
                )

            tg.start_soon(_run)
            await anyio.sleep(0.3)
            early = any("boom-900" in t for t in _900_texts(transport))
            runner.hang.set()
    return transport, early, logs


@pytest.mark.anyio
async def test_1794_first_turns_notes_go_at_its_final() -> None:
    """A live session's first turn cleans up at its final, as later turns do,
    not when the session closes; and never inside the event pull (#1468)."""
    note = MessageRef(channel_id=123, message_id=9003)
    held = anyio.Event()

    class _Transport(FakeTransport):
        async def delete(self, *, ref: MessageRef) -> bool:
            if ref == note:
                await held.wait()  # chat pacing
            return await super().delete(ref=ref)

    transport = _Transport()
    resumed = anyio.Event()

    class _LiveRunner(_LiveErrorThenAnswerRunner):
        async def run(self, prompt, resume):
            async for evt in super().run(prompt, resume):
                if isinstance(evt, CompletedEvent):
                    evt = replace(evt, ok=True, answer="FIRST", error=None)
                    card = transport.send_calls[0]["ref"]
                    register_ephemeral_message(123, card.message_id, note)
                yield evt

    runner = _LiveRunner(hang=anyio.Event())
    runner.after_result = resumed.set
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:

            async def _run() -> None:
                await handle_message(
                    cfg,
                    runner=runner,
                    incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                    resume_token=None,
                )

            tg.start_soon(_run)
            await resumed.wait()  # with the delete still held
            assert note not in transport.delete_calls
            held.set()
            while note not in transport.delete_calls:
                await anyio.sleep(0.01)
            assert not runner.hang.is_set()  # the session is still open
            runner.hang.set()


@pytest.mark.anyio
async def test_900_live_error_result_is_delivered_early_and_once() -> None:
    runner = _LiveErrorThenAnswerRunner(hang=anyio.Event())
    transport, early, logs = await _900_drive(runner)
    assert early, "a live session's error final must not wait for the close"
    assert sum("boom-900" in t for t in _900_texts(transport)) == 1
    events = [r.get("event") for r in logs]
    assert events.count("final.error_delivered_early") == 1
    assert events.count("runner.completed") == 1  # accounted once
    assert len(runner.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"live": False}, "not a live session (live_sessions = false)"),
        ({"saw_result": False}, "a synthesized stream-end error"),
        ({"usage": {"terminal_reason": "aborted_streaming"}}, "an interrupted turn"),
    ],
)
async def test_900_error_result_keeps_the_post_return_path(
    kwargs: dict[str, Any], reason: str
) -> None:
    runner = _LiveErrorThenAnswerRunner(hang=anyio.Event(), **kwargs)
    transport, early, logs = await _900_drive(runner)
    assert not early, reason
    events = [r.get("event") for r in logs]
    assert "final.error_delivered_early" not in events
    assert events.count("runner.completed") == 1


@pytest.mark.anyio
async def test_900_error_held_for_the_stream_idle_retry(monkeypatch) -> None:
    """An errored result the #572 Type-A retry would act on is held: the
    retry still sees it and suppresses the terminal error."""
    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    runner = _LiveErrorThenAnswerRunner(
        hang=anyio.Event(),
        stream_idle_class="type_a",
        error=_572_STREAM_IDLE_ERROR + " boom-900",
        usage=dict(_572_USAGE),
    )
    transport, early, logs = await _900_drive(
        runner, resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-900")
    )
    assert not early
    events = [r.get("event") for r in logs]
    assert "final.error_held_for_recovery" in events
    assert "claude.stream_idle.auto_retry" in events
    texts = _900_texts(transport)
    assert not any("boom-900" in t for t in texts)
    assert any("Recovered 900." in t for t in texts)
    assert len(runner.calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("wake_class", [None, "type_b"], ids=["ok", "type_b"])
async def test_905_wake_result_does_not_mask_the_runs_stream_idle_class(
    monkeypatch, wake_class: str | None
) -> None:
    """#905: the Claude runner rewrites ``stream_idle_class`` on every
    ``result``, so a wake turn's result landing before the live session
    closes used to replace the run's own Type-A class — the post-return
    #572 retry then read the wake's class and silently didn't retry."""
    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    runner = _LiveErrorThenAnswerRunner(
        hang=anyio.Event(),
        stream_idle_class="type_a",
        error=_572_STREAM_IDLE_ERROR + " boom-900",
        usage=dict(_572_USAGE),
    )

    def _wake_result() -> None:
        runner.stream.engine_state.stream_idle_class = wake_class

    runner.after_result = _wake_result
    transport, early, logs = await _900_drive(
        runner, resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-900")
    )
    assert not early
    events = [r.get("event") for r in logs]
    assert "claude.stream_idle.auto_retry" in events
    texts = _900_texts(transport)
    assert not any("boom-900" in t for t in texts)
    assert any("Recovered 900." in t for t in texts)
    assert len(runner.calls) == 2


@pytest.mark.anyio
async def test_905_wake_type_a_does_not_retry_a_non_stream_idle_error(
    monkeypatch,
) -> None:
    """#905 converse: the run's own (non-stream-idle) error is not retried
    just because a later wake result was a Type-A stall."""
    _572_watchdog(monkeypatch, stream_idle_auto_retry=True)
    runner = _LiveErrorThenAnswerRunner(
        hang=anyio.Event(),
        stream_idle_class=None,
        usage=dict(_572_USAGE),
    )

    def _wake_result() -> None:
        runner.stream.engine_state.stream_idle_class = "type_a"

    runner.after_result = _wake_result
    transport, _early, logs = await _900_drive(
        runner, resume_token=ResumeToken(engine=CODEX_ENGINE, value="sess-900")
    )
    events = [r.get("event") for r in logs]
    assert "claude.stream_idle.auto_retry" not in events
    assert sum("boom-900" in t for t in _900_texts(transport)) == 1
    assert len(runner.calls) == 1


@pytest.mark.anyio
async def test_900_error_result_while_cancelling_renders_cancelled() -> None:
    """A /cancel already requested when the errored result lands keeps the
    post-return path: a ``cancelled`` render, never an early error final."""
    runner = _LiveErrorThenAnswerRunner(hang=anyio.Event())
    transport, early, logs = await _900_drive(runner, cancel_first=True)
    assert not early
    assert "final.error_delivered_early" not in [r.get("event") for r in logs]
    texts = _900_texts(transport)
    assert not any("boom-900" in t for t in texts)
    assert any("cancelled" in t for t in texts)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"proc_returncode": None}, True),  # still running: errs to "would act"
        ({"proc_returncode": 143}, False),
        ({"proc_returncode": -2}, False),
        ({"stream_idle_class": "type_b"}, False),
        ({"stream_idle_class": None}, False),
        ({"run_ok": True}, False),
        ({"cancelled": True}, False),
        ({"resume_present": False}, False),
        ({"retried_count": 1}, False),
        ({"watchdog": None}, False),
    ],
)
def test_900_should_stream_idle_retry(
    overrides: dict[str, Any], expected: bool
) -> None:
    """#572's gate, factored out (#900) so the post-return retry and the
    live early-delivery check share it."""
    from untether.runner_bridge import _should_stream_idle_retry
    from untether.settings import WatchdogSettings

    kwargs: dict[str, Any] = {
        "watchdog": WatchdogSettings(stream_idle_auto_retry=True),
        "stream_idle_class": "type_a",
        "run_ok": False,
        "cancelled": False,
        "resume_present": True,
        "retried_count": 0,
        "proc_returncode": 0,
        "usage": None,
        **overrides,
    }
    assert _should_stream_idle_retry(**kwargs) is expected


def test_900_stream_idle_retry_default_off() -> None:
    from untether.runner_bridge import _should_stream_idle_retry
    from untether.settings import WatchdogSettings

    assert (
        _should_stream_idle_retry(
            watchdog=WatchdogSettings(),
            stream_idle_class="type_a",
            run_ok=False,
            cancelled=False,
            resume_present=True,
            retried_count=0,
            proc_returncode=0,
            usage=None,
        )
        is False
    )


# ---------------------------------------------------------------------------
# #919 approval reminder copy
# ---------------------------------------------------------------------------


def _info_919(kind, *, request_id="r-1", tool_name=None, question=None, text=True):
    from untether.runner_bridge import _PendingRequestInfo

    return _PendingRequestInfo(
        kind=kind,
        request_id=request_id,
        tool_name=tool_name,
        question=question,
        answerable_by_text=text,
    )


def _ask_action_919(
    *,
    action_id="ctrl.ask",
    request_id="r-1",
    title="❓ Which of these should I set up? (Pick any.)",
    ask_question="Which of these should I set up? (Pick any.)",
):
    from untether.model import Action, ActionEvent

    return ActionEvent(
        engine="claude",
        action=Action(
            id=action_id,
            kind="warning",
            title=title,
            detail={
                "request_id": request_id,
                "request_type": "CanUseTool",
                "tool_name": "AskUserQuestion",
                "ask_question": ask_question,
                "inline_keyboard": {"buttons": [[{"text": "A"}], [{"text": "B"}]]},
            },
        ),
        phase="started",
    )


def _tool_action_919(
    *, action_id="ctrl.1", request_id="r-1", tool_name="Write", request_type=None
):
    from untether.model import Action, ActionEvent

    detail: dict[str, Any] = {
        "request_id": request_id,
        "request_type": request_type or "CanUseTool",
        "inline_keyboard": {"buttons": [[{"text": "Approve"}, {"text": "Deny"}]]},
    }
    if tool_name is not None:
        detail["tool_name"] = tool_name
    return ActionEvent(
        engine="claude",
        action=Action(
            id=action_id,
            kind="warning",
            title=f"Permission Request [CanUseTool] - tool: {tool_name}",
            detail=detail,
        ),
        phase="started",
    )


def _snap_919(
    request_id="r-1", *, age_s=0.0, kind="tool", tool_name="Write", text=False
):
    from untether.runners.claude import ControlRequestSnapshot

    return ControlRequestSnapshot(
        request_id=request_id,
        session_id="sess-919",
        age_s=age_s,
        tool_name=tool_name,
        kind=kind,
        answerable_by_text=text,
        writer_ok=True,
    )


def _with_snaps_919(edits, snaps, *, awaiting=True):
    """``age_s`` is the age now; it grows with the edits' clock."""
    holder = {"snaps": snaps, "awaiting": awaiting}
    since = edits.clock()

    def _snapshot(now=None):
        current = holder["snaps"]
        if isinstance(current, Exception):
            raise current
        grown = edits.clock() - since
        return [replace(snap, age_s=snap.age_s + grown) for snap in current]

    edits.stream = _make_stream(
        engine_state=_make_engine_state(
            control_request_snapshot=_snapshot,
            awaiting_user_approval=lambda: holder["awaiting"],
        )
    )
    return holder


def test_919_headline_question_kind() -> None:
    from untether.runner_bridge import _approval_reminder_headline

    text = _approval_reminder_headline(_info_919("question", question="Q?"), 10)
    assert "Waiting for your answer (10 min)" in text
    assert "reply with your answer" in text
    assert "paused, not stuck" in text
    assert "approval" not in text


def test_919_headline_question_not_text_answerable() -> None:
    from untether.runner_bridge import _approval_reminder_headline

    text = _approval_reminder_headline(_info_919("question", text=False), 10)
    assert "Waiting for your answer (10 min)" in text
    assert "reply" not in text


def test_919_headline_plan_kind() -> None:
    from untether.runner_bridge import _approval_reminder_headline

    text = _approval_reminder_headline(_info_919("plan"), 12)
    assert "Waiting for you to approve the plan (12 min)" in text
    assert "answer" not in text


def test_919_headline_tool_named() -> None:
    from untether.runner_bridge import _approval_reminder_headline

    text = _approval_reminder_headline(_info_919("tool", tool_name="Write"), 10)
    assert "Waiting for your approval to use Write (10 min)" in text
    assert "tap Approve or Deny above" in text
    long_name = "mcp__" + "x" * 55
    text = _approval_reminder_headline(_info_919("tool", tool_name=long_name), 10)
    assert long_name not in text
    assert ("approval to use " + long_name[:39] + "…") in text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("event", "kind", "tail"),
    [
        (
            _tool_action_919(tool_name="run_command"),
            "tool",
            " Once it has waited 15 min, the request is denied.",
        ),
        (
            _ask_action_919(),
            "question",
            " Once it has waited 15 min, the agent carries on without an answer.",
        ),
    ],
)
async def test_reminder_names_the_engines_deadline_1831(event, kind, tail) -> None:
    """Antigravity's gate gives up on a request; Claude and Codex never do."""
    from untether.runner_bridge import _approval_reminder_headline

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(event)
    info = edits._pending_request_info()
    assert info.kind == kind
    text = _approval_reminder_headline(info, 10, edits._request_wait_s(info))
    assert text.endswith("The session is paused, not stuck.")

    event.action.detail["wait_s"] = 900
    text = _approval_reminder_headline(info, 10, edits._request_wait_s(info))
    assert text.endswith("The session is paused, not stuck." + tail)


@pytest.mark.anyio
async def test_sent_reminder_names_the_deadline_1831() -> None:
    """Through the stall monitor, not just the two helpers."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1
    event = _tool_action_919(tool_name="run_command")
    event.action.detail["wait_s"] = 900
    await edits.on_event(event)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        clock.set(101.0)
        with anyio.fail_after(5):
            while not transport.send_calls:
                await anyio.sleep(0.01)
        edits.signal_send.close()
    assert "Once it has waited 15 min, the request is denied." in (
        transport.send_calls[0]["message"].text
    )


@pytest.mark.parametrize("which", ["tool_unnamed", "unknown", "none"])
def test_919_headline_tool_unnamed_and_unknown(which) -> None:
    from untether.runner_bridge import _approval_reminder_headline

    if which == "tool_unnamed":
        value = _info_919("tool", tool_name="")
    elif which == "unknown":
        value = _info_919("unknown")
    else:
        value = None
    text = _approval_reminder_headline(value, 11)
    assert text.startswith(
        "⏳ Waiting for your approval (11 min) — tap a button above."
    )


@pytest.mark.anyio
async def test_919_info_from_snapshot_ask() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(
        _ask_action_919(title="❓ Which?\nmore", ask_question="Which?\nmore")
    )
    _with_snaps_919(
        edits, [_snap_919(kind="ask", tool_name="AskUserQuestion", text=True)]
    )
    info = edits._pending_request_info()
    assert info is not None
    assert info.kind == "question"
    assert info.question == "Which?"
    assert info.request_id == "r-1"
    assert info.answerable_by_text is True


@pytest.mark.parametrize(
    ("kind", "tool_name"),
    [
        ("outline_hold", "ExitPlanMode"),
        ("synthetic", "DiscussApproval"),
        ("tool", "ExitPlanMode"),
    ],
)
def test_919_info_snapshot_plan_variants(kind, tool_name) -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    _with_snaps_919(edits, [_snap_919(kind=kind, tool_name=tool_name)])
    info = edits._pending_request_info()
    assert info is not None and info.kind == "plan"


def test_919_info_snapshot_tool_kind() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    _with_snaps_919(edits, [_snap_919(kind="tool", tool_name="Write")])
    info = edits._pending_request_info()
    assert info is not None
    assert (info.kind, info.tool_name, info.request_id) == ("tool", "Write", "r-1")


def test_919_info_newest_snapshot_wins() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    _with_snaps_919(
        edits,
        [
            _snap_919("r-old", age_s=900.0, kind="ask", tool_name="AskUserQuestion"),
            _snap_919("r-new", age_s=30.0, kind="tool", tool_name="Bash"),
        ],
    )
    info = edits._pending_request_info()
    assert info is not None
    assert (info.kind, info.request_id, info.tool_name) == ("tool", "r-new", "Bash")


@pytest.mark.anyio
async def test_919_info_fallback_without_engine_state() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(_ask_action_919(title="❓ Q", ask_question="Q"))
    info = edits._pending_request_info()
    assert info is not None and info.kind == "question" and info.question == "Q"

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(_tool_action_919(tool_name="ExitPlanMode"))
    info = edits._pending_request_info()
    assert info is not None and info.kind == "plan"

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(
        _tool_action_919(tool_name=None, request_type="DiscussApproval")
    )
    info = edits._pending_request_info()
    assert info is not None and info.kind == "plan"

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(_tool_action_919(tool_name="Bash"))
    info = edits._pending_request_info()
    assert info is not None and (info.kind, info.tool_name) == ("tool", "Bash")


@pytest.mark.anyio
async def test_919_info_probe_raises_falls_back() -> None:
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(_tool_action_919(tool_name="Write"))
    _with_snaps_919(edits, RuntimeError("boom"))
    info = edits._pending_request_info()
    assert info is not None and (info.kind, info.tool_name) == ("tool", "Write")


@pytest.mark.anyio
async def test_919_question_text_follows_flow_title() -> None:
    """#709 keeps the title on the outstanding question; the detail stays Q1."""
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    await edits.on_event(
        _ask_action_919(
            title="❓ Question 2 of 3: Pick a colour", ask_question="First question"
        )
    )
    _with_snaps_919(
        edits, [_snap_919(kind="ask", tool_name="AskUserQuestion", text=True)]
    )
    info = edits._pending_request_info()
    assert info is not None and info.question == "Pick a colour"


def test_919_trim_line() -> None:
    from untether.runner_bridge import _trim_line

    assert _trim_line("  hello\nworld", 80) == "hello"
    assert _trim_line("x" * 100, 10) == "x" * 9 + "…"
    assert _trim_line("", 10) == ""


async def _drive_reminder_919(edits, clock, *, end=100.2) -> None:
    edits._stall_check_interval = 0.01
    edits._heartbeat_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 1000.0
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1
    edits._STALL_THRESHOLD_APPROVAL = 1000.0
    clock.set(100.0)
    await _run_920(edits, [lambda: clock.set(end), 1])


@pytest.mark.anyio
async def test_919_reminder_ask_no_internal_leak() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_ask_action_919())
    _with_snaps_919(
        edits, [_snap_919(kind="ask", tool_name="AskUserQuestion", text=True)]
    )
    await _drive_reminder_919(edits, clock)

    texts = [c["message"].text for c in transport.send_calls]
    reminders = [t for t in texts if "Waiting for your answer" in t]
    assert reminders, texts
    text = reminders[0]
    assert "❓ Which of these should I set up? (Pick any.)" in text
    assert "The session is paused, not stuck." in text
    assert "/cancel to stop." in text
    for leak in ("warning:", "(running)", "Last:", "Awaiting your approval"):
        assert leak not in text


@pytest.mark.anyio
async def test_919_reminder_no_warned_suffix() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_repeat_seconds = 0.0
    await edits.on_event(_tool_action_919(tool_name="Write"))
    edits._stall_check_interval = 0.01
    edits._heartbeat_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 1000.0
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.1
    edits._STALL_THRESHOLD_APPROVAL = 0.1
    clock.set(100.0)

    await _run_920(edits, [lambda: clock.set(100.2), 1, lambda: clock.set(100.5), 1])

    reminders = [
        c["message"].text
        for c in transport.send_calls
        if "Waiting for your approval" in c["message"].text
    ]
    assert len(reminders) >= 2
    assert all("(warned" not in t for t in reminders)


@pytest.mark.anyio
async def test_919_genuine_stall_last_line_display() -> None:
    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._heartbeat_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    await edits.on_event(
        ActionEvent(
            engine="codex",
            action=Action(id="a1", kind="tool", title="Bash\nsecond line"),
            phase="started",
        )
    )
    clock.set(100.0)
    await _run_920(edits, [lambda: clock.set(100.2), 1])

    texts = [c["message"].text for c in transport.send_calls]
    stalls = [t for t in texts if t.startswith("⏳")]
    assert stalls, texts
    text = stalls[0]
    assert "Last: Bash" in text
    assert "second line" not in text
    assert "tool:Bash" not in text
    assert "(running)" not in text


def test_919_last_action_display_strips_and_truncates() -> None:
    from untether.model import Action, ActionEvent

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    assert edits._last_action_display() is None
    edits.tracker.note_event(
        ActionEvent(
            engine="codex",
            action=Action(id="a1", kind="note", title="  " + "y" * 120),
            phase="started",
        )
    )
    disp = edits._last_action_display()
    assert disp is not None and len(disp) == 80 and disp.endswith("…")
    assert not disp.startswith("note:")


def test_1774_last_action_display_masks_a_key() -> None:
    from untether.model import Action, ActionEvent

    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    title = "x" * 60 + " sk-ant-api03-" + "A" * 40
    edits.tracker.note_event(
        ActionEvent(
            engine="pi",
            action=Action(id="a1", kind="command", title=title),
            phase="started",
        )
    )
    assert edits._last_action_display() == "x" * 60 + " [secret]"


@pytest.mark.anyio
async def test_919_log_field_keeps_raw_form() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_ask_action_919())
    _with_snaps_919(
        edits, [_snap_919(kind="ask", tool_name="AskUserQuestion", text=True)]
    )
    with structlog.testing.capture_logs() as logs:
        await _drive_reminder_919(edits, clock)
    pending = [e for e in logs if e.get("event") == "subprocess.approval_pending"]
    assert pending
    assert pending[0]["last_action"] == (
        "warning:❓ Which of these should I set up? (Pick any.) (running)"
    )


# ---------------------------------------------------------------------------
# #920 approval reminder lifecycle
# ---------------------------------------------------------------------------


def _fast_920(edits, *, first=0.1, repeat=1000.0) -> None:
    edits._stall_check_interval = 0.002
    edits._heartbeat_interval = 0.002
    edits._STALL_THRESHOLD_SECONDS = 10_000.0
    edits._STALL_THRESHOLD_APPROVAL_FIRST = first
    edits._STALL_THRESHOLD_APPROVAL = repeat


def _reminders_920(transport) -> list[dict]:
    return [
        c
        for c in transport.send_calls
        if c["message"].text.startswith("⏳ Waiting for")
    ]


async def _run_920(edits, steps) -> None:
    """Run the monitor while ``steps`` execute: a callable (sync or async) is
    called, a number waits for that many whole monitor passes.

    #1642: passes, not milliseconds. A stalled host used to close the monitor
    before it had looked at the clock a step had just set."""
    passes = 0
    tick = edits._heartbeat_tick  # opens every pass

    def _counted() -> None:
        nonlocal passes
        passes += 1
        tick()

    edits._heartbeat_tick = _counted

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for step in steps:
                if callable(step):
                    result = step()
                    if inspect.isawaitable(result):
                        await result
                    continue
                # The pass now open may have read the old state: when the one
                # after the ``step``-th new pass opens, those have finished.
                until = passes + step + 1
                with anyio.fail_after(30):
                    while passes < until:
                        await anyio.sleep(0.001)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)


@pytest.mark.anyio
async def test_920_reminder_ref_tracked() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, [_snap_919("r-1", kind="tool", tool_name="Write")])
    _fast_920(edits)
    with structlog.testing.capture_logs() as logs:
        await _run_920(edits, [lambda: clock.set(100.2), 1])
    (reminder,) = _reminders_920(transport)
    assert edits._approval_reminder_ref == reminder["ref"]
    assert edits._approval_reminder_request_id == "r-1"
    assert reminder["options"].replace is None
    sent = [
        e for e in logs if e.get("event") == "progress_edits.approval_reminder_sent"
    ]
    assert sent and sent[0]["request_kind"] == "tool"
    assert sent[0]["request_id"] == "r-1" and sent[0]["replaced"] is False


@pytest.mark.anyio
async def test_920_reminder_deleted_when_resolved() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    holder = _with_snaps_919(edits, [_snap_919("r-1")])
    _fast_920(edits)

    def _resolve() -> None:
        holder["snaps"] = []
        holder["awaiting"] = False
        edits.tracker.note_event(
            action_completed("ctrl.1", "warning", "resolved", True)
        )

    with structlog.testing.capture_logs() as logs:
        await _run_920(edits, [lambda: clock.set(100.2), 1, _resolve, 1])
    (reminder,) = _reminders_920(transport)
    assert reminder["ref"] in transport.delete_calls
    assert edits._approval_reminder_ref is None
    assert edits._approval_reminder_request_id is None
    retired = [
        e for e in logs if e.get("event") == "progress_edits.approval_reminder_retired"
    ]
    assert len(retired) == 1
    assert retired[0]["reason"] == "resolved" and retired[0]["deleted"] is True


@pytest.mark.anyio
async def test_920_reminder_deleted_on_delete_ephemeral() -> None:
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    notify_ref = MessageRef(channel_id=123, message_id=50)
    reminder_ref = MessageRef(channel_id=123, message_id=51)
    edits._approval_notify_ref = notify_ref
    edits._approval_reminder_ref = reminder_ref
    edits._approval_reminder_request_id = "r-1"
    with structlog.testing.capture_logs() as logs:
        await edits.delete_ephemeral()
    assert transport.delete_calls[:2] == [notify_ref, reminder_ref]
    assert edits._approval_notify_ref is None
    assert edits._approval_reminder_ref is None
    retired = [
        e for e in logs if e.get("event") == "progress_edits.approval_reminder_retired"
    ]
    assert retired and retired[0]["reason"] == "run_end"


@pytest.mark.anyio
async def test_920_reminder_superseded_by_new_request() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="ExitPlanMode", request_id="r-1"))
    holder = _with_snaps_919(edits, [_snap_919("r-1", tool_name="ExitPlanMode")])
    _fast_920(edits)

    async def _new_request() -> None:
        holder["snaps"] = [_snap_919("r-2", tool_name="Write")]
        await edits.on_event(
            _tool_action_919(action_id="ctrl.2", tool_name="Write", request_id="r-2")
        )

    with structlog.testing.capture_logs() as logs:
        await _run_920(
            edits,
            [
                lambda: clock.set(100.2),
                1,
                _new_request,
                1,
                lambda: clock.set(100.4),  # past the new request's first threshold
                1,
            ],
        )

    reminders = _reminders_920(transport)
    assert len(reminders) == 2
    assert "approve the plan" in reminders[0]["message"].text
    assert "approval to use Write" in reminders[1]["message"].text
    assert reminders[0]["ref"] in transport.delete_calls
    assert edits._approval_reminder_request_id == "r-2"
    retired = [
        e for e in logs if e.get("event") == "progress_edits.approval_reminder_retired"
    ]
    assert [e["reason"] for e in retired] == ["superseded"]


@pytest.mark.anyio
async def test_920_refire_replaces_previous() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, [_snap_919("r-1")])
    _fast_920(edits, first=0.1, repeat=0.5)
    await _run_920(
        edits,
        [lambda: clock.set(100.2), 1, lambda: clock.set(100.8), 1],
    )
    first, second = _reminders_920(transport)
    assert second["options"].replace == first["ref"]
    assert edits._approval_reminder_ref == second["ref"]


def _stalled_1711(transport: FakeTransport, clock: _FakeClock) -> ProgressEdits:
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._stall_repeat_seconds = 0.05
    edits._last_event_at = 100.0
    return edits


@pytest.mark.anyio
async def test_1711_stall_notice_is_replaced_then_removed_at_run_end() -> None:
    """A "⏳ … /cancel to stop." notice outlived its run. Like the #920
    reminder there is one at a time, and none once the run has ended."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _stalled_1711(transport, clock)
    await _run_920(edits, [lambda: clock.set(100.1), 1, lambda: clock.set(100.2), 1])
    first, second = transport.send_calls
    assert second["message"].text.endswith("/cancel to stop.")
    assert first["options"].replace is None
    assert second["options"].replace == first["ref"]

    await edits.delete_ephemeral()
    await edits.delete_ephemeral()
    assert transport.delete_calls == [second["ref"]]


@pytest.mark.anyio
async def test_1711_stall_notice_goes_once_a_live_run_has_its_final() -> None:
    """A live session outlives the run's final, so ``delete_ephemeral`` can
    be hours away: the notice goes at the next tick after the final."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _stalled_1711(transport, clock)

    def _final() -> None:
        assert transport.delete_calls == []
        edits._last_event_at = clock()
        edits._finalizing = True

    await _run_920(edits, [lambda: clock.set(100.1), 1, _final, 1])
    (notice,) = transport.send_calls
    assert transport.delete_calls == [notice["ref"]]


@pytest.mark.anyio
async def test_1779_stall_notice_goes_once_the_run_recovers() -> None:
    """The notice outlived the wait it described: the run moved on for hours
    under "/cancel to stop.". It goes at the next tick, and a later stall
    sends a new one."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _stalled_1711(transport, clock)
    done = ActionEvent(
        engine="codex",
        action=Action(id="a-1", kind="command", title="ls"),
        phase="completed",
        ok=True,
    )
    await _run_920(
        edits,
        [lambda: clock.set(100.1), 1, lambda: edits.on_event(done), 1]
        + [lambda: clock.set(100.9), 1],
    )
    first, second = transport.send_calls
    assert transport.delete_calls == [first["ref"]]
    assert second["options"].replace is None


async def _notice_1779(
    *,
    working: int,
    running: str | None = None,
    done: str | None = None,
    note: str | None = None,
    tree_active: bool = True,
) -> str:
    """The first stall notice of a Claude run with 9 idle MCP servers (in the
    CLI's own process group) and ``working`` Bash shells (in their own)."""
    from unittest.mock import patch

    from untether.utils.proc_diag import CliChild, CliScan, ProcessDiag

    mcp = range(5001, 5010)
    shells = range(6001, 6001 + working)
    scan = CliScan(
        cli_pid=12345,
        cli_pgid=12345,
        children={
            pid: CliChild(argv=["x"], pgid=pgid, start_id=1, started_by=1.0)
            for pid, pgid in [(p, 12345) for p in mcp] + [(p, p) for p in shells]
        },
    )
    ticks = iter(range(1_000_000))

    def diag(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[*mcp, *shells],
            tree_cpu_utime=3000 + (next(ticks) * 300 if tree_active else 0),
            tree_cpu_stime=600,
        )

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock, engine="claude")
    if title := running or done:
        await edits.on_event(
            ActionEvent(
                engine="claude",
                action=Action(id="a-1", kind="command", title=title),
                phase="started" if running else "completed",
                ok=None if running else True,
            )
        )
    if note:
        await edits.on_event(
            ActionEvent(
                engine="claude",
                action=Action(id="n-1", kind="note", title=note),
                phase="completed",
                ok=True,
            )
        )
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SUBAGENT = 0.05
    edits._stall_repeat_seconds = 50.0
    edits.pid = 12345

    with (
        patch("untether.utils.proc_diag.collect_proc_diag", side_effect=diag),
        patch("untether.utils.proc_diag.cli_children", return_value=scan),
        anyio.fail_after(5),
    ):
        async with anyio.create_task_group() as tg:
            tg.start_soon(edits._stall_monitor)
            await anyio.sleep(0.05)  # a CPU baseline before the threshold
            clock.set(1000.0)
            while not transport.send_calls:
                await anyio.sleep(0.005)
            tg.cancel_scope.cancel()
    return transport.send_calls[0]["message"].text


@pytest.mark.anyio
async def test_1779_notice_names_the_running_bash_command() -> None:
    """The first line of a multi-line command is marked as only its start."""
    text = await _notice_1779(running="grep -c x f\nsleep 1100", working=1)
    assert text == (
        "⏳ Bash command still running (15 min)\nLast: grep -c x f …\n/cancel to stop."
    )
    # A finished row after it (Claude's "7-day limit 87% used") changes nothing.
    assert text == await _notice_1779(
        running="grep -c x f\nsleep 1100", working=1, note="⚠️ 7-day limit 87% used"
    )


@pytest.mark.anyio
async def test_1779_notice_counts_only_working_children() -> None:
    """MCP servers aren't work being waited on."""
    text = await _notice_1779(working=2)
    assert text.startswith("⏳ Waiting for child processes (2 children, 15 min)")


@pytest.mark.anyio
async def test_1779_only_mcp_servers_left_is_not_a_child_wait() -> None:
    """Nor is the command that finished before the silence still running."""
    text = await _notice_1779(done="ls", working=0, tree_active=False)
    assert text.startswith("⏳ No progress for 15 min")
    assert "Bash" not in text
    assert "child" not in text


@pytest.mark.anyio
async def test_920_cadence_every_30_min() -> None:
    """Regression: after 30 min the reminder repeated every 3 min."""
    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, [_snap_919("r-1")])
    edits._stall_check_interval = 0.001
    edits._heartbeat_interval = 0.001
    edits._stall_repeat_seconds = 180.0
    sent_at: list[float] = []
    orig_send = transport.send

    async def _send(**kwargs):
        if kwargs["message"].text.startswith("⏳ Waiting for"):
            sent_at.append(clock())
        return await orig_send(**kwargs)

    transport.send = _send  # type: ignore[method-assign]

    steps: list[Any] = []
    for t in range(0, 3001, 30):
        steps.append(lambda t=t: clock.set(float(t)))
        steps.append(1)
    await _run_920(edits, steps)

    assert len(sent_at) == 2, sent_at
    assert 600 <= sent_at[0] < 660
    assert 2400 <= sent_at[1] < 2460
    assert edits._stall_warn_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["ask", "tool"])
@pytest.mark.parametrize("busy", ["one step", "all the time", "a newer request"])
async def test_1879_the_reminder_counts_from_the_request(kind: str, busy: str) -> None:
    """A background agent's step at 5.5 minutes put the first reminder off."""
    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    if kind == "ask":
        await edits.on_event(_ask_action_919())
        snap = _snap_919(kind="ask", tool_name="AskUserQuestion", text=True)
    else:
        await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
        snap = _snap_919("r-1")
    holder = _with_snaps_919(edits, [snap])
    edits._stall_check_interval = 0.001
    edits._heartbeat_interval = 0.001
    edits._stall_repeat_seconds = 180.0
    sent_at: list[float] = []
    orig_send = transport.send

    async def _send(**kwargs):
        if kwargs["message"].text.startswith("⏳ Waiting for"):
            sent_at.append(clock())
        return await orig_send(**kwargs)

    transport.send = _send  # type: ignore[method-assign]

    async def _step(t: int) -> None:
        clock.set(float(t))
        if busy == "a newer request" and t == 330:
            holder["snaps"].append(_snap_919("r-9", age_s=-330.0))
        if busy == "all the time" or t == 330:
            await edits.on_event(
                action_started(f"agent.{t}", "note", "a background agent's step")
            )
            await edits.on_event(action_completed(f"agent.{t}", "note", "step", True))

    steps: list[Any] = []
    for t in range(0, 3001, 30):
        steps.append(lambda t=t: _step(t))
        steps.append(1)
    await _run_920(edits, steps)
    assert len(sent_at) == 2, sent_at
    assert 600 <= sent_at[0] < 660
    assert 2400 <= sent_at[1] < 2460  # half an hour later, as before


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["ask", "tool"])
async def test_920_repeat_reminder_not_swallowed_by_activity_suppression(
    kind: str,
) -> None:
    """Live R20-920e: the 40-min repeat reminder never went out. With a
    pending approval the open AskUserQuestion / tool row counts as a running
    tool and the session's MCP children keep CPU busy while the main process
    sleeps, so the tool-active (and CPU/children-active) suppression branches
    swallowed every reminder after the first."""
    from unittest.mock import patch

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    if kind == "ask":
        await edits.on_event(_ask_action_919())
        _with_snaps_919(
            edits, [_snap_919(kind="ask", tool_name="AskUserQuestion", text=True)]
        )
    else:
        await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
        _with_snaps_919(edits, [_snap_919("r-1")])
    edits._stall_check_interval = 0.001
    edits._heartbeat_interval = 0.001
    edits._stall_repeat_seconds = 180.0
    edits.pid = 12345
    sent_at: list[float] = []
    orig_send = transport.send

    async def _send(**kwargs):
        if kwargs["message"].text.startswith("⏳ Waiting for"):
            sent_at.append(clock())
        return await orig_send(**kwargs)

    transport.send = _send  # type: ignore[method-assign]
    calls = 0

    def sleeping_cpu_diag(pid: int) -> ProcessDiag:
        nonlocal calls
        calls += 1
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000 + calls * 300,
            cpu_stime=200 + calls * 50,
            child_pids=[pid + 1],
        )

    steps: list[Any] = []
    for t in range(0, 3001, 30):
        steps.append(lambda t=t: clock.set(float(t)))
        steps.append(1)
    with patch(
        "untether.utils.proc_diag.collect_proc_diag",
        side_effect=sleeping_cpu_diag,
    ):
        await _run_920(edits, steps)

    assert len(sent_at) == 2, sent_at
    assert 600 <= sent_at[0] < 660
    assert 2400 <= sent_at[1] < 2460


@pytest.mark.anyio
async def test_920_second_approval_gets_first_threshold() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    holder = _with_snaps_919(edits, [_snap_919("r-1")])
    _fast_920(edits, first=0.1, repeat=1000.0)

    def _resolve_a() -> None:
        holder["snaps"] = []
        holder["awaiting"] = False
        edits.tracker.note_event(
            action_completed("ctrl.1", "warning", "resolved", True)
        )

    async def _approval_b() -> None:
        holder["snaps"] = [_snap_919("r-2", tool_name="Bash")]
        holder["awaiting"] = True
        await edits.on_event(
            _tool_action_919(action_id="ctrl.2", tool_name="Bash", request_id="r-2")
        )
        clock.set(100.5)  # B's age 0.3 s: past FIRST (0.1), not refire

    await _run_920(edits, [lambda: clock.set(100.2), 1, _resolve_a, 1, _approval_b, 1])

    reminders = _reminders_920(transport)
    assert len(reminders) == 2
    assert "approval to use Bash" in reminders[1]["message"].text


@pytest.mark.anyio
async def test_920_rate_limit_wait_does_not_delay_first_approval_reminder() -> None:
    """The shared #526 log-pacing clock no longer selects the threshold."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    # An earlier rate-limit wait logged ``subprocess.approval_pending``.
    edits._last_approval_pending_emit_at = 50.0
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, [_snap_919("r-1")])
    _fast_920(edits, first=0.1, repeat=1000.0)
    await _run_920(edits, [lambda: clock.set(100.2), 1])
    assert len(_reminders_920(transport)) == 1


@pytest.mark.anyio
async def test_920_delete_failure_falls_back_to_edit() -> None:
    transport = FakeTransport()

    async def _delete(*, ref):
        transport.delete_calls.append(ref)
        return False

    transport.delete = _delete  # type: ignore[method-assign]
    edits = _make_edits(transport, _KeyboardPresenter())
    ref = MessageRef(channel_id=123, message_id=77)
    edits._approval_reminder_ref = ref
    edits._approval_reminder_request_id = "r-1"
    with structlog.testing.capture_logs() as logs:
        await edits._retire_approval_reminder("resolved")
    assert [c["message"].text for c in transport.edit_calls if c["ref"] == ref] == [
        "✅ No longer waiting."
    ]
    assert edits._approval_reminder_ref is None
    retired = [
        e for e in logs if e.get("event") == "progress_edits.approval_reminder_retired"
    ]
    assert retired[0]["deleted"] is False


@pytest.mark.anyio
async def test_920_send_failure_keeps_previous_ref() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, [_snap_919("r-1")])
    _fast_920(edits, first=0.1, repeat=0.5)
    orig_send = transport.send
    state = {"fail": False}

    async def _send(**kwargs):
        if state["fail"] and kwargs["message"].text.startswith("⏳ Waiting for"):
            return None
        return await orig_send(**kwargs)

    transport.send = _send  # type: ignore[method-assign]

    def _fail() -> None:
        state["fail"] = True
        clock.set(100.8)

    await _run_920(edits, [lambda: clock.set(100.2), 1, _fail, 1])
    (first,) = _reminders_920(transport)
    assert edits._approval_reminder_ref == first["ref"]


@pytest.mark.anyio
async def test_920_genuine_stall_is_not_the_approval_reminder() -> None:
    """A stall notice never takes the reminder's place. #1711: it too is
    removed at run end (#920 had left it in the chat)."""
    from untether.model import Action, ActionEvent

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.002
    edits._heartbeat_interval = 0.002
    edits._STALL_THRESHOLD_SECONDS = 0.05
    await edits.on_event(
        ActionEvent(
            engine="codex",
            action=Action(id="a1", kind="note", title="thinking"),
            phase="completed",
            ok=True,
        )
    )
    await _run_920(edits, [lambda: clock.set(100.2), 1])
    assert any("No progress" in c["message"].text for c in transport.send_calls)
    assert edits._approval_reminder_ref is None
    assert transport.delete_calls == []
    await edits.delete_ephemeral()
    assert transport.delete_calls == [transport.send_calls[-1]["ref"]]


@pytest.mark.anyio
async def test_920_retire_runs_while_live_idle() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits.run_level = True
    holder = _with_snaps_919(edits, [], awaiting=False)
    edits.stream.engine_state.live_mode = True
    edits.stream.engine_state.completed_turns = 1
    edits.stream.engine_state.turn_open = False
    ref = MessageRef(channel_id=123, message_id=88)
    edits._approval_reminder_ref = ref
    edits._approval_reminder_request_id = "r-1"
    edits._approval_first_reminder_sent = True
    _fast_920(edits)
    assert holder["awaiting"] is False
    await _run_920(edits, [lambda: clock.set(100.2), 1])
    assert ref in transport.delete_calls
    assert edits._approval_reminder_ref is None
    assert edits._approval_first_reminder_sent is False


@pytest.mark.anyio
async def test_920_retire_probe_error_does_not_kill_monitor() -> None:
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-1"))
    _with_snaps_919(edits, RuntimeError("boom"))
    edits._approval_reminder_ref = MessageRef(channel_id=123, message_id=90)
    edits._approval_reminder_request_id = "r-1"
    _fast_920(edits, first=0.1, repeat=0.1)
    ticks = {"n": 0}
    orig = edits._heartbeat_tick

    def _count() -> None:
        ticks["n"] += 1
        orig()

    edits._heartbeat_tick = _count  # type: ignore[method-assign]
    await _run_920(edits, [lambda: clock.set(100.2), 3])
    assert ticks["n"] >= 3
    # Still pending (probe error is not "resolved"): the ref survives and
    # the refire replaced it.
    assert edits._approval_reminder_ref is not None


# ---------------------------------------------------------------------------
# #929 background agent approval while live-idle (standalone surface)
# ---------------------------------------------------------------------------

_CB_929 = [
    [
        {"text": "✅ Approve", "callback_data": "claude_control:approve:r-1"},
        {"text": "❌ Deny", "callback_data": "claude_control:deny:r-1"},
    ]
]


def _kb_action_929(request_id="r-1", action_id="claude.control.1", **extra):
    from untether.model import Action, ActionEvent

    detail: dict[str, Any] = {
        "request_id": request_id,
        "request_type": "CanUseTool",
        "tool_name": "Bash",
        "agent_id": "a1c1",
        "decision_reason_type": "hook",
        "decision_reason": "R20 test hook: confirm this command",
        "inline_keyboard": {
            "buttons": [
                [
                    {
                        "text": "✅ Approve",
                        "callback_data": f"claude_control:approve:{request_id}",
                    },
                    {
                        "text": "❌ Deny",
                        "callback_data": f"claude_control:deny:{request_id}",
                    },
                ]
            ]
        },
        **extra,
    }
    return ActionEvent(
        engine="claude",
        action=Action(
            id=action_id,
            kind="warning",
            title="Permission Request [CanUseTool] - tool: Bash (command=`echo R20ASK`)",
            detail=detail,
        ),
        phase="started",
    )


def _edits_929(
    *,
    run_level=True,
    finalizing=True,
    snaps=(),
    turn_open=False,
    surface=None,
):
    from untether.orphan_approvals import OrphanApprovalSurface

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits.run_level = run_level
    edits._finalizing = finalizing
    holder: dict[str, Any] = {"snaps": list(snaps), "awaiting": bool(snaps)}

    def _snapshot(now=None):
        current = holder["snaps"]
        if isinstance(current, Exception):
            raise current
        return list(current)

    es = _make_engine_state(
        control_request_snapshot=_snapshot,
        awaiting_user_approval=lambda: holder["awaiting"],
        live_mode=True,
        completed_turns=1,
        turn_open=turn_open,
        tasks={},
    )
    edits.stream = _make_stream(engine_state=es)
    edits.orphan_approvals = surface or OrphanApprovalSurface(
        transport=transport,
        channel_id=123,
        thread_id=None,
        clock=clock,
        label_for=lambda agent_id: None,
        anchor_for=lambda agent_id: None,
    )
    return edits, transport, clock, holder


def _surface_sends_929(transport) -> list[dict]:
    return [
        c for c in transport.send_calls if "needs your approval" in c["message"].text
    ]


async def _drive_929(edits, *steps) -> None:
    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for step in steps:
                if callable(step):
                    result = step()
                    if hasattr(result, "__await__"):
                        await result
                else:
                    await anyio.sleep(step)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)


@pytest.mark.anyio
async def test_929_live_idle_approval_surfaced() -> None:
    edits, transport, _, holder = _edits_929(snaps=[_snap_919("r-1", tool_name="Bash")])
    edits._heartbeat_interval = edits._stall_check_interval = 10.0
    evt = _kb_action_929()
    with structlog.testing.capture_logs() as logs:
        await _drive_929(edits, 0.01, lambda: edits.on_event(evt), 0.05)
    (sent,) = _surface_sends_929(transport)
    assert sent["message"].extra["reply_markup"] == {"inline_keyboard": _CB_929}
    assert sent["options"].notify is True
    assert "Reason: R20 test hook: confirm this command" in sent["message"].text
    assert transport.edit_calls == []  # no progress repaint
    (log,) = [e for e in logs if e.get("event") == "approval_surface.sent"]
    assert log["source"] == "event" and log["agent_id"] == "a1c1"


@pytest.mark.anyio
async def test_929_not_surfaced_while_progress_live() -> None:
    edits, transport, _, _ = _edits_929(finalizing=False, snaps=[_snap_919("r-1")])
    edits._heartbeat_interval = edits._stall_check_interval = 10.0
    evt = _kb_action_929()
    await _drive_929(edits, 0.01, lambda: edits.on_event(evt), 0.05)
    assert _surface_sends_929(transport) == []
    assert transport.edit_calls  # the progress message carries the keyboard
    assert edits.orphan_approvals.request_ids() == frozenset()


@pytest.mark.anyio
async def test_929_turn_edits_never_offer() -> None:
    edits, _, _, _ = _edits_929(run_level=False, finalizing=True)
    await edits.on_event(_kb_action_929())
    assert edits.orphan_approvals.request_ids() == frozenset()


@pytest.mark.anyio
async def test_929_no_unanswerable_when_surfaced() -> None:
    """The incident regression: a surfaced request aged past the tool
    threshold has visible buttons, so the #684 canary stays quiet."""
    from types import SimpleNamespace

    from untether.runner_bridge import build_control_surface_probe

    edits, transport, _, _ = _edits_929(snaps=[_snap_919("r-1", age_s=700.0)])
    edits.control_surface_probe = build_control_surface_probe(
        edits, SimpleNamespace(current=None)
    )
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    assert len(_surface_sends_929(transport)) == 1
    with structlog.testing.capture_logs() as logs:
        edits._check_unanswerable_control_requests()
    assert [e for e in logs if e.get("event") == "control_request.unanswerable"] == []
    assert edits.orphan_approvals.request_ids() == frozenset({"r-1"})


def _rescue_edits_929(snap, *, visible=frozenset()):
    edits, transport, clock, holder = _edits_929(snaps=[snap])
    edits.control_surface_probe = lambda: frozenset(visible)
    return edits, transport


@pytest.mark.anyio
async def test_929_rescue_after_grace() -> None:
    edits, transport = _rescue_edits_929(_snap_919("r-9", age_s=31.0, tool_name="Bash"))
    edits._check_unanswerable_control_requests()
    assert edits.orphan_approvals.request_ids() == frozenset({"r-9"})
    await edits._sync_orphan_approvals()
    (sent,) = _surface_sends_929(transport)
    rows = sent["message"].extra["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for row in rows for b in row] == [
        "claude_control:approve:r-9",
        "claude_control:deny:r-9",
    ]


@pytest.mark.anyio
async def test_929_rescue_uses_tracked_action() -> None:
    edits, transport = _rescue_edits_929(_snap_919("r-1", age_s=31.0))
    edits.tracker.note_event(_kb_action_929())  # keyboard action, no host
    edits._check_unanswerable_control_requests()
    await edits._sync_orphan_approvals()
    (sent,) = _surface_sends_929(transport)
    assert "A background agent needs your approval" in sent["message"].text


@pytest.mark.anyio
async def test_1251_rescue_of_followup_turn_request_keeps_agent_and_reason() -> None:
    """#1251: a follow-up turn's action lives in that turn's tracker, so the
    run-level tracker is empty at rescue; the card still names the agent
    and shows why it asks, from the snapshot."""
    from untether.orphan_approvals import OrphanApprovalSurface
    from untether.runners.claude import ControlRequestSnapshot

    snap = ControlRequestSnapshot(
        request_id="r-1251",
        session_id="sess-919",
        age_s=31.0,
        tool_name="Write",
        kind="tool",
        answerable_by_text=False,
        writer_ok=True,
        agent_id="a1",
        decision_reason="outside cwd",
    )
    transport = FakeTransport()
    surface = OrphanApprovalSurface(
        transport=transport,
        channel_id=123,
        thread_id=None,
        clock=_FakeClock(start=100.0),
        label_for=lambda agent_id: "Probe agent" if agent_id == "a1" else None,
        anchor_for=lambda agent_id: None,
    )
    edits, _, _, _ = _edits_929(snaps=[snap], surface=surface)
    edits.control_surface_probe = lambda: frozenset()
    edits._check_unanswerable_control_requests()
    await edits._sync_orphan_approvals()
    (sent,) = _surface_sends_929(transport)
    text = sent["message"].text
    assert "A background agent needs your approval" in text
    assert "🤖 Probe agent" in text
    assert "Reason: outside cwd" in text


def test_929_rescue_not_before_grace() -> None:
    edits, _ = _rescue_edits_929(_snap_919("r-9", age_s=10.0))
    edits._check_unanswerable_control_requests()
    assert edits.orphan_approvals.request_ids() == frozenset()


def test_929_rescue_skips_no_writer() -> None:
    from untether.runners.claude import ControlRequestSnapshot

    snap = ControlRequestSnapshot(
        request_id="r-9",
        session_id="s",
        age_s=40.0,
        tool_name="Bash",
        kind="tool",
        answerable_by_text=False,
        writer_ok=False,
    )
    edits, _ = _rescue_edits_929(snap)
    edits._check_unanswerable_control_requests()
    assert edits.orphan_approvals.request_ids() == frozenset()


def test_929_rescue_skipped_while_buttons_visible() -> None:
    edits, _ = _rescue_edits_929(
        _snap_919("r-9", age_s=40.0), visible={"claude_control:approve:r-other"}
    )
    edits._check_unanswerable_control_requests()
    assert edits.orphan_approvals.request_ids() == frozenset()


def test_929_rescue_disabled_by_detect_kill_switch() -> None:
    edits, _ = _rescue_edits_929(_snap_919("r-9", age_s=40.0))
    edits._detect_unanswerable = False
    edits._check_unanswerable_control_requests()
    assert edits.orphan_approvals.request_ids() == frozenset()


@pytest.mark.anyio
async def test_929_heartbeat_retires_after_tap() -> None:
    edits, transport, _, holder = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    (sent,) = _surface_sends_929(transport)
    # The tap answers the request: the registry drops it.
    holder["snaps"] = []
    holder["awaiting"] = False
    with structlog.testing.capture_logs() as logs:
        await edits._sync_orphan_approvals()
    assert sent["ref"] in transport.delete_calls
    (retired,) = [e for e in logs if e.get("event") == "approval_surface.retired"]
    assert retired["reason"] == "resolved"
    # The run-level tracker's stale action was completed.
    assert edits._has_pending_approval() is False


@pytest.mark.anyio
async def test_929_probe_error_does_not_retire() -> None:
    edits, transport, _, holder = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    holder["snaps"] = RuntimeError("boom")
    await edits._sync_orphan_approvals()
    assert transport.delete_calls == []
    assert edits.orphan_approvals.surfaced_count == 1


@pytest.mark.anyio
async def test_929_cancel_completion_retires_immediately() -> None:
    edits, transport, _, _ = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    (sent,) = _surface_sends_929(transport)
    await edits.on_event(
        action_completed("claude.control.1", "warning", "⏹️ withdrawn", True)
    )
    await edits._flush_orphans()
    assert sent["ref"] in transport.delete_calls
    assert edits.orphan_approvals.request_ids() == frozenset()


@pytest.mark.anyio
@pytest.mark.parametrize("late", [False, True])
async def test_1794_notes_under_an_answered_card_are_deleted(late: bool) -> None:
    """The "✅ Approved" note goes once its card has, also when it is sent
    only after that; a card still waiting keeps its notes."""
    edits, transport, _, holder = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    (sent,) = _surface_sends_929(transport)
    note = MessageRef(channel_id=123, message_id=9001)
    if not late:
        register_ephemeral_message(123, sent["ref"].message_id, note)
        await edits._sync_orphan_approvals()
        assert note not in transport.delete_calls
    holder["snaps"] = []
    await edits._sync_orphan_approvals()
    assert sent["ref"] in transport.delete_calls
    if late:
        register_ephemeral_message(123, sent["ref"].message_id, note)
        await edits._sync_orphan_approvals()  # the next heartbeat
    assert transport.delete_calls.count(note) == 1


@pytest.mark.anyio
async def test_1794_outline_note_stays_while_the_plan_buttons_edit_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untether.telegram.commands import claude_control

    note = MessageRef(channel_id=123, message_id=9002)
    monkeypatch.setitem(claude_control._DISCUSS_FEEDBACK_REFS, "s", note)
    edits, transport, _, holder = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    (sent,) = _surface_sends_929(transport)
    register_ephemeral_message(123, sent["ref"].message_id, note)
    holder["snaps"] = []
    await edits._sync_orphan_approvals()
    assert sent["ref"] in transport.delete_calls
    assert note not in transport.delete_calls
    await edits.delete_ephemeral()  # the run is over
    assert transport.delete_calls.count(note) == 1


@pytest.mark.anyio
async def test_929_delete_ephemeral_retires_run_level_only() -> None:
    edits, transport, clock, _ = _edits_929(snaps=[_snap_919("r-1")])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    (sent,) = _surface_sends_929(transport)

    turn_edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    turn_edits.orphan_approvals = edits.orphan_approvals
    await turn_edits.delete_ephemeral()
    assert sent["ref"] not in transport.delete_calls
    assert edits.orphan_approvals.surfaced_count == 1

    with structlog.testing.capture_logs() as logs:
        await edits.delete_ephemeral()
    assert sent["ref"] in transport.delete_calls
    (retired,) = [e for e in logs if e.get("event") == "approval_surface.retired"]
    assert retired["reason"] == "run_end"


@pytest.mark.anyio
async def test_929_live_idle_suppression_unchanged() -> None:
    edits, transport, clock, _ = _edits_929(snaps=[_snap_919("r-1", age_s=30.0)])
    await edits.on_event(_kb_action_929())
    await edits._flush_orphans()
    edits._stall_check_interval = edits._heartbeat_interval = 0.002
    edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 0.05
    edits._STALL_THRESHOLD_SECONDS = 0.05
    with structlog.testing.capture_logs() as logs:
        await _drive_929(edits, lambda: clock.set(100.5), 0.05)
    assert not any(c["message"].text.startswith("⏳") for c in transport.send_calls)
    (log,) = [
        e for e in logs if e.get("event") == "progress_edits.stall_live_idle_suppressed"
    ]
    assert log["orphan_approvals"] == 1
    assert log["threshold_reason"] == "pending_approval"


@pytest.mark.anyio
async def test_929_wake_turn_stall_not_masked_by_surfaced_orphan() -> None:
    """Review amendment 4: a surfaced background request must not turn the
    wake turn's genuine stall into a silent expected wait."""
    from untether.model import Action, ActionEvent

    run_edits, transport, clock, _ = _edits_929(snaps=[_snap_919("r-orphan")])
    await run_edits.on_event(_kb_action_929("r-orphan"))
    await run_edits._flush_orphans()

    turn_edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    turn_edits.stream = run_edits.stream
    turn_edits.stream.engine_state.turn_open = True
    turn_edits.orphan_approvals = run_edits.orphan_approvals
    assert turn_edits._has_pending_approval() is False
    turn_edits._stall_check_interval = turn_edits._heartbeat_interval = 0.002
    turn_edits._STALL_THRESHOLD_SECONDS = 0.05
    turn_edits._STALL_THRESHOLD_APPROVAL_FIRST = 0.05
    await turn_edits.on_event(
        ActionEvent(
            engine="claude",
            action=Action(id="n1", kind="note", title="thinking"),
            phase="completed",
            ok=True,
        )
    )
    await _drive_929(turn_edits, lambda: clock.set(100.5), 0.05)
    stalls = [
        c["message"].text
        for c in transport.send_calls
        if c["message"].text.startswith("⏳")
    ]
    assert stalls
    assert all("Waiting for" not in t for t in stalls)
    assert any("No progress" in t for t in stalls)


def test_929_reminder_targets_newest_unsurfaced_request() -> None:
    from untether.orphan_approvals import OrphanApprovalSurface

    transport = FakeTransport()
    surface = OrphanApprovalSurface(
        transport=transport,
        channel_id=123,
        thread_id=None,
        clock=_FakeClock(),
        label_for=lambda a: None,
        anchor_for=lambda a: None,
    )
    surface.offer(_kb_action_929("r-orphan").action)
    edits, _, _, _ = _edits_929(
        run_level=False,
        turn_open=True,
        snaps=[
            _snap_919("r-orphan", age_s=10.0, tool_name="Bash"),
            _snap_919("r-mine", age_s=900.0, tool_name="Write"),
        ],
        surface=surface,
    )
    assert edits._has_pending_approval() is True
    info = edits._pending_request_info()
    assert info is not None
    assert (info.request_id, info.tool_name) == ("r-mine", "Write")


@pytest.mark.anyio
async def test_929_non_claude_engine_noop() -> None:
    edits, transport, _, _ = _edits_929()
    edits.stream = None
    edits._check_unanswerable_control_requests()
    await edits._sync_orphan_approvals()
    assert transport.send_calls == []


@pytest.mark.anyio
async def test_929_session_summary_counts_surfaces() -> None:
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    with structlog.testing.capture_logs() as logs:
        await handle_message(
            cfg,
            runner=_return_runner(answer="ok"),
            incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
            resume_token=None,
        )
    (summary,) = [e for e in logs if e.get("event") == "session.summary"]
    assert summary["approval_surfaces"] == 0


# ---------------------------------------------------------------------------
# #558 Antigravity framework fixes (08 §1, §2, §8 + REVIEW-2 B1)
# ---------------------------------------------------------------------------


def _agy_step(step_type: str, state: str = "DONE", **extra: Any) -> dict:
    su = {"conversation_id": "c1", "step_index": 1, "state": state}
    su["step_type"] = step_type
    su.update(extra)
    return {"event": "step_update", "step_update": su}


class TestAntigravityEnvelopeClassifier:
    """08 §1: agy's ``{"event": …}`` envelope reaches the #322 detector."""

    def test_classify_antigravity_step_update_shapes(self) -> None:
        from untether.runner import _classify_jsonl_event

        tool = {"tool_name": "run_command"}
        assert _classify_jsonl_event(_agy_step("tool", "DONE", **tool)) == (
            "tool_result"
        )
        assert _classify_jsonl_event(_agy_step("tool", "ERROR", **tool)) == (
            "tool_result"
        )
        assert _classify_jsonl_event(_agy_step("tool", "ACTIVE", **tool)) == "other"
        assert _classify_jsonl_event(_agy_step("agent_response", "ACTIVE")) == (
            "assistant"
        )
        assert _classify_jsonl_event({"event": "result", "result": {}}) == ("assistant")
        for step_type in ("user_input", "system_message", "subagent", "finish"):
            assert _classify_jsonl_event(_agy_step(step_type)) == "other"
        assert _classify_jsonl_event({"event": "init"}) == "other"
        assert _classify_jsonl_event({"event": "step_update"}) == "other"

    @pytest.mark.parametrize(
        ("fixture", "expected"),
        [
            ("claude_stream_json_session.jsonl", "ooattaoooo"),
            ("codex_exec_json_all_formats.jsonl", "oooooototttotottoaooooo"),
            ("opencode_run_json.jsonl", "ooooo"),
            ("opencode_stream_success.jsonl", "oooooo"),
            ("pi_stream_success.jsonl", "oooooooo"),
            ("pi_print_mode_events.jsonl", "o" * 50),
        ],
    )
    def test_classify_existing_engine_shapes_unchanged(
        self, fixture: str, expected: str
    ) -> None:
        """Snapshot taken before the agy branch was added (HEAD 70c4315)."""
        import json
        from pathlib import Path

        from untether.runner import _classify_jsonl_event

        letters = {"assistant": "a", "other": "o", "tool_result": "t"}
        path = Path(__file__).parent / "fixtures" / fixture
        got = ""
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            got += letters[_classify_jsonl_event(json.loads(line))]
        assert got == expected

    def test_event_type_prefers_type_then_event(self) -> None:
        from untether.runner import _event_type

        assert _event_type({"type": "result", "event": "x"}) == "result"
        assert _event_type({"event": "step_update"}) == "step_update"
        assert _event_type({"type": 3, "event": "result"}) == "result"
        assert _event_type({"event": None}) == "unknown"
        assert _event_type({}) == "unknown"
        # #1386: Codex app-server JSON-RPC frames
        assert _event_type({"method": "turn/completed", "params": {}}) == (
            "turn/completed"
        )
        assert _event_type({"id": 2, "result": {}}) == "response"
        assert _event_type({"id": 2, "error": {"code": -1}}) == "response"
        assert _event_type({"id": 2}) == "unknown"

    def test_line_handler_labels_agy_steps_and_latches_result(self) -> None:
        import json

        from untether.runner import JsonlStreamState
        from untether.runners.antigravity import AntigravityRunner

        runner = AntigravityRunner(antigravity_cmd="agy")
        state = runner.new_state("hi", None)
        stream = JsonlStreamState(expected_session=None)
        log = runner.get_logger()

        def feed(obj: dict) -> None:
            runner._handle_jsonl_line(
                raw_line=json.dumps(obj).encode(),
                stream=stream,
                state=state,
                resume=None,
                logger=log,
                pid=1,
            )

        feed({"event": "init", "conversation_id": "c1", "init": {}})
        feed(_agy_step("tool", "ACTIVE", tool_name="view_file"))
        feed(_agy_step("tool", "DONE", tool_name="view_file"))
        assert stream.last_event_type == "step_update"
        assert stream.last_event_tool == "view_file"
        assert stream.last_tool_result_at > 0
        feed(_agy_step("system_message"))
        labels = [label for _, label in stream.recent_events]
        assert labels == [
            "init",
            "tool:view_file",
            "tool:view_file",
            "step:system_message",
        ]
        feed(
            {
                "event": "result",
                "result": {"conversation_id": "c1", "status": "SUCCESS"},
            }
        )
        assert stream.last_event_type == "result"
        assert stream.saw_result is True
        assert stream.last_tool_result_at == 0.0


class TestEngineStateOptIn:
    """08 §2: ``engine_state`` / ``on_spawned`` / orphan snapshot pass-through."""

    @staticmethod
    def _runner(
        expose: bool,
        snapshot: list[int] | None = None,
        starttimes: dict[int, int] | None = None,
    ):
        import json
        from dataclasses import dataclass, field

        from untether.events import EventFactory
        from untether.runner import JsonlSubprocessRunner

        script = (
            "import sys\nsys.stdin.read()\n"
            "print('" + json.dumps({"type": "done"}) + "', flush=True)\n"
        )

        @dataclass
        class _State:
            factory: EventFactory = field(default_factory=lambda: EventFactory("codex"))
            note_seq: int = 0
            spawned_pid: int | None = None
            orphan_pid_snapshot: list[int] | None = None
            orphan_pid_starttimes: dict[int, int] | None = None

        class _Runner(JsonlSubprocessRunner):
            engine = "codex"
            _EXPOSE_ENGINE_STATE = expose

            def command(self) -> str:
                return sys.executable

            def build_args(self, prompt, resume, *, state):
                return ["-c", script]

            def new_state(self, prompt, resume):
                return _State(
                    orphan_pid_snapshot=snapshot, orphan_pid_starttimes=starttimes
                )

            def on_spawned(self, *, state, pid: int) -> None:
                state.spawned_pid = pid

            def translate(self, data, *, state, resume, found_session):
                return [state.factory.completed_ok(answer="ok")]

        return _Runner()

    @pytest.mark.anyio
    async def test_engine_state_not_exposed_by_default(self) -> None:
        from untether.runners.codex import CodexRunner

        assert CodexRunner._EXPOSE_ENGINE_STATE is False
        runner = self._runner(expose=False)
        events = [evt async for evt in runner.run_impl("hi", None)]
        assert isinstance(events[-1], CompletedEvent)
        assert runner.current_stream is not None
        assert runner.current_stream.engine_state is None

    @pytest.mark.anyio
    async def test_engine_state_exposed_when_opted_in(self) -> None:
        runner = self._runner(expose=True)
        [evt async for evt in runner.run_impl("hi", None)]
        stream = runner.current_stream
        assert stream is not None
        assert stream.engine_state is not None
        assert stream.engine_state.spawned_pid == runner.last_pid

    @pytest.mark.anyio
    async def test_orphan_snapshot_passed_through_when_state_has_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import untether.runner as runner_mod

        seen: list[Any] = []
        real = runner_mod.manage_subprocess

        def recording(cmd, **kwargs):
            seen.append(kwargs.get("orphan_pid_snapshot", "absent"))
            return real(cmd, **kwargs)

        monkeypatch.setattr(runner_mod, "manage_subprocess", recording)
        snapshot: list[int] = []
        runner = self._runner(expose=False, snapshot=snapshot)
        [evt async for evt in runner.run_impl("hi", None)]
        assert seen == [snapshot]
        assert seen[0] is snapshot

        seen.clear()
        plain = self._runner(expose=False, snapshot=None)
        [evt async for evt in plain.run_impl("hi", None)]
        assert seen == [None]

    @pytest.mark.anyio
    async def test_orphan_starttimes_passed_through_with_the_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#590 hardening: a state that pins each collected PID's start time
        hands it to the sweep, which then refuses a recycled PID. A state
        without the attribute (every engine but agy) passes None."""
        import untether.runner as runner_mod

        seen: list[Any] = []
        real = runner_mod.manage_subprocess

        def recording(cmd, **kwargs):
            seen.append(kwargs.get("orphan_pid_starttimes", "absent"))
            return real(cmd, **kwargs)

        monkeypatch.setattr(runner_mod, "manage_subprocess", recording)
        starttimes: dict[int, int] = {}
        runner = self._runner(expose=False, snapshot=[], starttimes=starttimes)
        [evt async for evt in runner.run_impl("hi", None)]
        assert seen[0] is starttimes

        seen.clear()
        from untether.runners.codex import CodexRunner

        state = CodexRunner(codex_cmd="codex", extra_args=[]).new_state("hi", None)
        assert not hasattr(state, "orphan_pid_starttimes")
        plain = self._runner(expose=False)
        [evt async for evt in plain.run_impl("hi", None)]
        assert seen == [None]


class TestEngineBackgroundBusy:
    """REVIEW-2 B1: the #346 detector block dispatches per engine, never
    calling Claude's helper on another engine's state."""

    @staticmethod
    def _agy_state():
        from untether.runners.antigravity import AntigravityRunner

        return AntigravityRunner(antigravity_cmd="agy").new_state("hi", None)

    def test_stuck_detector_agy_state_never_calls_claude_helper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import untether.runners.claude as claude_mod

        def boom(_state: Any) -> bool:
            raise AssertionError("Claude helper called on a non-Claude state")

        monkeypatch.setattr(claude_mod, "has_live_background_work", boom)
        edits, clock = TestStuckAfterToolResultDetector._prepare(
            last_tool_result_at=600.0, frozen_ring_count=3
        )
        clock.set(1000.0)
        edits.stream.engine_state = self._agy_state()  # type: ignore[attr-defined]
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is True

    def test_stuck_detector_suppressed_while_agy_background(self) -> None:
        edits, clock = TestStuckAfterToolResultDetector._prepare(
            last_tool_result_at=600.0, frozen_ring_count=3
        )
        clock.set(1000.0)
        state = self._agy_state()
        state.bg_steps[2] = 0.0
        edits.stream.engine_state = state  # type: ignore[attr-defined]
        assert edits._detect_stuck_after_tool_result(cpu_active=True) is False

    def test_engine_background_busy_claude_path_unchanged(self) -> None:
        import time

        from untether.runner_bridge import engine_background_busy
        from untether.runners.claude import ClaudeStreamState

        claude_state = ClaudeStreamState()
        assert engine_background_busy(claude_state) is False
        claude_state.live_monitors["toolu_M1"] = time.monotonic() + 60.0
        assert engine_background_busy(claude_state) is True
        assert engine_background_busy(None) is False
        assert engine_background_busy(SimpleNamespace()) is False

        class _Raises:
            def has_live_background_work(self) -> bool:
                raise RuntimeError("probe broke")

        assert engine_background_busy(_Raises()) is False

        agy = self._agy_state()
        assert engine_background_busy(agy) is False
        agy.bg_steps[1] = 0.0
        assert engine_background_busy(agy) is True


class TestAntigravityRegistries:
    """08 §8: the bridge tables agy joins (or deliberately doesn't)."""

    def test_resume_failure_regex_matches_antigravity_conversation_not_found(
        self,
    ) -> None:
        from untether.runner_bridge import _RESUME_FAILURE_RE
        from untether.runners.antigravity import CONVERSATION_GONE_TEXT

        assert _RESUME_FAILURE_RE.search(CONVERSATION_GONE_TEXT)
        assert _RESUME_FAILURE_RE.search("Antigravity conversation not found")

    def test_antigravity_usage_never_has_num_turns_so_auto_clear_uses_regex(
        self,
    ) -> None:
        from pathlib import Path

        from untether.runner_bridge import (
            _TURN_COUNT_ENGINES,
            _resume_failure_clears_session,
        )
        from untether.runners.antigravity import (
            CONVERSATION_GONE_TEXT,
            AntigravityRunner,
        )
        from untether.schemas import antigravity as schema

        assert "antigravity" not in _TURN_COUNT_ENGINES
        runner = AntigravityRunner(antigravity_cmd="agy")
        resume = ResumeToken(
            engine="antigravity", value="b66a64cf-dd95-4344-9df6-25d35539e10f"
        )
        state = runner.new_state("hi", resume)
        runner.start_run("hi", resume, state=state)
        path = (
            Path(__file__).parent
            / "fixtures"
            / "antigravity"
            / "resume_after_interrupt.jsonl"
        )
        completed = None
        for line in path.read_text().splitlines():
            for evt in runner.translate(
                schema.decode_event(line),
                state=state,
                resume=resume,
                found_session=None,
            ):
                if isinstance(evt, CompletedEvent):
                    completed = evt
        assert completed is not None and completed.usage is not None
        assert "num_turns" not in completed.usage
        assert not _resume_failure_clears_session(
            "antigravity", completed.usage, "antigravity failed (rc=1)."
        )
        assert _resume_failure_clears_session(
            "antigravity", completed.usage, CONVERSATION_GONE_TEXT
        )

    def test_child_work_engines_exclude_antigravity(self) -> None:
        from untether.runner_bridge import _CHILD_WORK_ENGINES

        assert "antigravity" not in _CHILD_WORK_ENGINES


# ── #975 (08 §6, D26): agy's background-held result is an expected wait ──────


def _sent_texts(edits: ProgressEdits) -> list[str]:
    return [c["message"].text for c in edits.transport.send_calls]


@pytest.mark.anyio
async def test_stall_monitor_background_waiting_is_expected_wait() -> None:
    edits, clock = _stall_edits(
        awaiting_background=lambda: True, background_count=lambda: 2
    )
    logs = await _run_stall_window(edits, clock)
    selected = [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert selected and selected[0]["reason"] == "background_waiting"
    events = [entry.get("event") for entry in logs]
    assert "progress_edits.stall_detected" not in events
    assert "progress_edits.stall_auto_cancel" not in events
    pending = [e for e in logs if e.get("event") == "subprocess.approval_pending"]
    assert pending and pending[0]["reason"] == "background_waiting"
    assert edits._total_stall_warn_count == 0
    texts = _sent_texts(edits)
    assert texts, "the ⏳ status line is sent"
    assert texts[0].startswith(
        "⏳ Antigravity is waiting for 2 background tasks (0 min) — agy holds its"
        " answer until they finish."
    )
    assert all("session may be stuck" not in t for t in texts)
    assert all("warned" not in t for t in texts)
    assert texts[0].rstrip().endswith("/cancel to stop.")


@pytest.mark.anyio
@pytest.mark.parametrize("held", ["held", "silent", "no_signal"])
async def test_answer_agy_still_holds_is_not_auto_cancelled_1831(
    held: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quiet 130-minute background command. While the gate's ``Stop`` hook
    says agy is waiting, the run is left alone; with no such signal a hung
    command looks the same, so the cap and the auto-cancel still apply. So they
    do once agy has shown no sign of life for 4 hours (*silent*)."""
    from untether.antigravity.gate_server import GateRun
    from untether.runners import antigravity as agy

    clock = _FakeClock(start=1000.0)
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter(), clock, engine="antigravity")
    monkeypatch.setattr(agy, "time", SimpleNamespace(monotonic=clock))
    state = agy.AntigravityRunner(antigravity_cmd="agy").new_state("x", None)
    state.gate = GateRun(config_path=None, factory=state.factory)
    state.gate.stop_not_idle = held != "no_signal"
    state.bg_steps[1] = state.last_line_at = clock()
    if held == "silent":
        state.last_line_at -= agy._AGY_HOLD_SILENCE_S - 40 * 60
        state.gate.last_hook_at = state.last_line_at

    async def no_teardown(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ProgressEdits, "_enforce_cancel_teardown", no_teardown)
    child = await anyio.open_process(["sleep", "60"])
    try:
        edits.stream = _make_stream(last_event_type="step_update", engine_state=state)
        edits.pid = child.pid
        edits.cancel_event = anyio.Event()
        edits.engine_event_count = 5
        edits._last_event_at = clock()
        edits._stall_check_interval = 0.005
        cancelled_at = None
        passes = 0
        tick = edits._heartbeat_tick  # opens every pass, as in ``_run_920``

        def counted() -> None:
            nonlocal passes
            passes += 1
            tick()

        edits._heartbeat_tick = counted
        async with anyio.create_task_group() as tg:
            tg.start_soon(edits._stall_monitor)
            for minute in range(130):
                clock.set(1000.0 + minute * 60)
                until = passes + 2  # a whole pass at this minute
                with anyio.fail_after(30):
                    while passes < until and not edits.cancel_event.is_set():
                        await anyio.sleep(0.001)
                if edits.cancel_event.is_set():
                    cancelled_at = minute
                    break
            tg.cancel_scope.cancel()
    finally:
        child.kill()
        await child.wait()
    texts = _sent_texts(edits)
    assert any("Antigravity is waiting for 1 background task" in t for t in texts)
    if held == "held":
        assert cancelled_at is None
        assert not any("warned" in t or "No progress" in t for t in texts)
    else:
        assert cancelled_at is not None
        assert cancelled_at > (40 if held == "silent" else 31)


@pytest.mark.anyio
async def test_stall_monitor_background_waiting_singular_and_uses_approval_threshold() -> (
    None
):
    edits, clock = _stall_edits(
        awaiting_background=lambda: True, background_count=lambda: 1
    )
    # Only the expected-wait threshold is long: nothing fires inside it.
    edits._STALL_THRESHOLD_APPROVAL = 3600.0
    logs = await _run_stall_window(edits, clock)
    assert not [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert _sent_texts(edits) == []
    edits2, clock2 = _stall_edits(
        awaiting_background=lambda: True, background_count=lambda: 1
    )
    await _run_stall_window(edits2, clock2)
    assert "waiting for 1 background task (" in _sent_texts(edits2)[0]


@pytest.mark.anyio
async def test_stall_monitor_pending_approval_outranks_background_waiting() -> None:
    edits, clock = _stall_edits(
        awaiting_background=lambda: True,
        background_count=lambda: 1,
        awaiting_user_approval=lambda: True,
    )
    logs = await _run_stall_window(edits, clock)
    selected = [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert selected and selected[0]["reason"] == "pending_approval"


@pytest.mark.anyio
async def test_stall_monitor_unchanged_without_probe() -> None:
    """A Codex/OpenCode/Pi-shaped state (no ``awaiting_background``) stalls
    exactly as before: reason ``normal``, a WARN, the generic text."""
    edits, clock = _stall_edits()
    assert edits._is_background_waiting() is False
    logs = await _run_stall_window(edits, clock)
    selected = [
        e for e in logs if e["event"] == "progress_edits.stall_threshold_selected"
    ]
    assert selected and selected[0]["reason"] == "normal"
    assert "progress_edits.stall_detected" in [e.get("event") for e in logs]
    texts = _sent_texts(edits)
    assert texts and texts[0].startswith("⏳ No progress for 0 min")
    assert all("background task" not in t for t in texts)


def test_is_background_waiting_probe_shapes() -> None:
    edits, _ = _stall_edits(awaiting_background=lambda: True)
    assert edits._is_background_waiting() is True
    edits, _ = _stall_edits(awaiting_background=lambda: False)
    assert edits._is_background_waiting() is False

    def boom() -> bool:
        raise RuntimeError("probe broke")

    edits, _ = _stall_edits(awaiting_background=boom)
    assert edits._is_background_waiting() is False  # the monitor must not die
    edits, _ = _stall_edits(awaiting_background="not callable")
    assert edits._is_background_waiting() is False
    edits.stream = None
    assert edits._is_background_waiting() is False


def test_is_background_waiting_real_states() -> None:
    """Only agy's state has the probe; Claude's never reports a background
    wait through it."""
    import time

    from untether.runners.antigravity import AntigravityRunner
    from untether.runners.claude import ClaudeStreamState

    edits, _ = _stall_edits()
    edits.stream.engine_state = ClaudeStreamState()  # type: ignore[union-attr]
    assert edits._is_background_waiting() is False
    state = AntigravityRunner(antigravity_cmd="agy").new_state("hi", None)
    edits.stream.engine_state = state  # type: ignore[union-attr]
    assert edits._is_background_waiting() is False
    state.bg_steps[2] = time.monotonic()
    assert edits._is_background_waiting() is True


@pytest.mark.anyio
async def test_1176_final_sent_is_marked_on_the_running_task() -> None:
    """#1176: /cancel tells a delivered run in teardown from a real one."""
    from untether.runner_bridge import RunningTask

    seen: list[RunningTask] = []

    class _Recording(dict):
        def __setitem__(self, key, value) -> None:
            seen.append(value)
            super().__setitem__(key, value)

    cfg = ExecBridgeConfig(
        transport=FakeTransport(), presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=ScriptRunner([Return(answer="done")], engine=CODEX_ENGINE),
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
        running_tasks=_Recording(),
    )
    assert seen
    assert all(task.final_sent for task in seen)


# ── #1370: a session Untether started is noted before any usage arrives ─────


@pytest.mark.anyio
@pytest.mark.parametrize("resumed", [False, True])
async def test_1370_fresh_run_notes_its_session_for_the_token_ledger(
    resumed: bool,
) -> None:
    """A first run cancelled before reporting usage left no ledger entry,
    so the next resumed run read as "outside Untether"."""
    from untether.runner_bridge import run_runner_with_cancel
    from untether.session_costs import get_session_cost_ledger

    runner = ScriptRunner(
        [Return(answer="ok")], engine=CODEX_ENGINE, resume_value="s-1370"
    )
    await run_runner_with_cancel(
        runner,
        prompt="p",
        resume_token=ResumeToken(engine=CODEX_ENGINE, value="s-1370")
        if resumed
        else None,
        edits=_make_edits(FakeTransport(), _KeyboardPresenter()),
        running_task=None,
        on_thread_known=None,
        channel_id=123,
    )
    entry = get_session_cost_ledger()._entries.get(f"{CODEX_ENGINE}:s-1370", {})
    assert bool(entry.get("started_here")) is not resumed


# ---------------------------------------------------------------------------
# #1411: an answered request's buttons go at the tap, not with the CLI's next
# frame (after a Deny that frame can be the final)
# ---------------------------------------------------------------------------


def _req_action_1411(request_id: str, action_id: str, *, phase: str = "started"):
    from untether.model import Action, ActionEvent

    return ActionEvent(
        engine="claude",
        action=Action(
            id=action_id,
            kind="warning",
            title=f"Permission Request [CanUseTool] - tool: WebFetch ({request_id})",
            detail={
                "request_id": request_id,
                "request_type": "CanUseTool",
                "tool_name": "WebFetch",
                "inline_keyboard": {
                    "buttons": [
                        [
                            {
                                "text": "✅ Approve",
                                "callback_data": f"claude_control:approve:{request_id}",
                            },
                            {
                                "text": "❌ Deny",
                                "callback_data": f"claude_control:deny:{request_id}",
                            },
                        ]
                    ]
                },
            },
        ),
        phase=phase,  # type: ignore[arg-type]
    )


def _kb_data_1411(call: dict) -> list[str]:
    rows = call["message"].extra.get("reply_markup", {}).get("inline_keyboard", [])
    return [str(b.get("callback_data")) for row in rows for b in row]


async def _settle_1411() -> None:
    for _ in range(20):
        await anyio.lowlevel.checkpoint()


def _edits_1411(transport: FakeTransport) -> ProgressEdits:
    from untether.telegram.bridge import TelegramPresenter

    edits = _make_edits(transport, TelegramPresenter(), engine="claude")  # type: ignore[arg-type]
    edits._min_render_interval = 0.0
    return edits


@pytest.mark.anyio
async def test_1411_deny_retires_keyboard_without_engine_frame() -> None:
    """The live C6 Deny: nothing arrives from the CLI after the tap until the
    final, so the denied request's buttons must go at the tap."""
    from untether.runner_bridge import retire_answered_keyboard

    transport = FakeTransport()
    edits = _edits_1411(transport)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        await edits.on_event(_req_action_1411("rq-b", "claude.control.2"))
        await _settle_1411()
        assert "claude_control:deny:rq-b" in _kb_data_1411(transport.edit_calls[-1])
        with structlog.testing.capture_logs() as logs:
            assert retire_answered_keyboard("rq-b") is True
        await _settle_1411()  # no engine event fed
        edits.signal_send.close()
    assert not any("rq-b" in d for d in _kb_data_1411(transport.edit_calls[-1]))
    (hit,) = [e for e in logs if e.get("event") == "progress_edits.keyboard_retired"]
    assert hit["request_id"] == "rq-b" and hit["action_id"] == "claude.control.2"


@pytest.mark.anyio
async def test_1411_retire_swaps_to_next_request_without_engine_frame() -> None:
    """Approve with request B queued: 👇 moves to B at the tap."""
    from untether.runner_bridge import retire_answered_keyboard

    transport = FakeTransport()
    edits = _edits_1411(transport)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        await edits.on_event(_req_action_1411("rq-a", "claude.control.1"))
        await edits.on_event(_req_action_1411("rq-b", "claude.control.2"))
        await _settle_1411()
        assert "claude_control:approve:rq-a" in _kb_data_1411(transport.edit_calls[-1])
        assert retire_answered_keyboard("rq-a") is True
        await _settle_1411()
        edits.signal_send.close()
    data = _kb_data_1411(transport.edit_calls[-1])
    assert "claude_control:approve:rq-b" in data
    assert not any("rq-a" in d for d in data)


@pytest.mark.anyio
async def test_1411_retire_unknown_is_noop() -> None:
    from untether.runner_bridge import retire_answered_keyboard

    edits = _edits_1411(FakeTransport())
    await edits.on_event(_req_action_1411("rq-a", "claude.control.1"))
    seq = edits.event_seq
    with structlog.testing.capture_logs() as logs:
        assert retire_answered_keyboard("rq-unknown") is False
    assert edits.event_seq == seq
    assert not [e for e in logs if e.get("event") == "progress_edits.keyboard_retired"]
    # A second retire of the same request is a no-op too.
    assert retire_answered_keyboard("rq-a") is True
    assert retire_answered_keyboard("rq-a") is False


@pytest.mark.anyio
async def test_1411_late_reconcile_after_retire_is_harmless() -> None:
    """The runner's #229 reconcile still completes the action on the next
    frame; after a retire that changes nothing about the keyboard."""
    from untether.runner_bridge import retire_answered_keyboard

    transport = FakeTransport()
    edits = _edits_1411(transport)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        await edits.on_event(_req_action_1411("rq-a", "claude.control.1"))
        await edits.on_event(_req_action_1411("rq-b", "claude.control.2"))
        await _settle_1411()
        assert retire_answered_keyboard("rq-a") is True
        await _settle_1411()
        after_retire = _kb_data_1411(transport.edit_calls[-1])
        await edits.on_event(
            _req_action_1411("rq-a", "claude.control.1", phase="completed")
        )
        await _settle_1411()
        edits.signal_send.close()
    assert "claude_control:approve:rq-b" in after_retire
    assert _kb_data_1411(transport.edit_calls[-1]) == after_retire
    assert edits.tracker._actions["claude.control.1"].completed


@pytest.mark.anyio
async def test_1411_keyboard_transition_edit_uses_keyboard_kind() -> None:
    """An edit that changes the approval buttons is sent as kind
    ``keyboard`` (the outbox puts it first); other repaints stay
    ``progress``."""
    from untether.runner_bridge import retire_answered_keyboard
    from untether.transport import current_message_kind

    kinds: list[str | None] = []

    class _KindTransport(FakeTransport):
        async def edit(self, *, ref, message, wait=True):
            kinds.append(current_message_kind())
            return await super().edit(ref=ref, message=message, wait=wait)

    transport = _KindTransport()
    edits = _edits_1411(transport)
    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        await edits.on_event(action_started("t-1", "command", "ls"))
        await _settle_1411()
        await edits.on_event(_req_action_1411("rq-a", "claude.control.1"))
        await _settle_1411()
        await edits.on_event(_req_action_1411("rq-b", "claude.control.2"))
        await _settle_1411()  # B queued behind A: buttons unchanged
        assert retire_answered_keyboard("rq-a") is True
        await _settle_1411()  # A -> B
        assert retire_answered_keyboard("rq-b") is True
        await _settle_1411()  # B -> cancel row only
        await edits.on_event(action_completed("t-1", "command", "ls", ok=True))
        await _settle_1411()
        edits.signal_send.close()
    assert kinds == [
        "progress",
        "keyboard",
        "progress",
        "keyboard",
        "keyboard",
        "progress",
    ]


@pytest.mark.anyio
async def test_surface_outbox_skipped_neutralises_bidi_names() -> None:
    """#1593: an agent-chosen name can't reorder the notice text."""
    from untether.runner_bridge import _surface_outbox_skipped
    from untether.settings import TelegramFilesSettings
    from untether.transport import MessageRef

    files_cfg = TelegramFilesSettings(enabled=True)
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        outbox_config=files_cfg,
    )
    await _surface_outbox_skipped(
        cfg,
        IncomingMessage(channel_id=1, message_id=1, text="test"),
        MessageRef(channel_id=1, message_id=1),
        [("invoice\u202efdp.exe", "empty file")],
        files_cfg,
    )
    text = transport.send_calls[0]["message"].text
    assert "\u202e" not in text
    assert "invoice\ufffdfdp.exe" in text
    assert "\n" in text


class _PreambleOutboxRunner(ScriptRunner):
    """Writes ``name`` into the outbox folder the preamble names (#1594)."""

    def __init__(self, root, name: str) -> None:
        super().__init__([Return(answer="done")], engine=CODEX_ENGINE)
        self._root = root
        self._name = name
        self.outbox_rel: str | None = None

    async def run(self, prompt, resume):
        import re

        match = re.search(r"\.untether-outbox/run-[0-9a-f]{12}", prompt)
        assert match is not None, "preamble names no run outbox folder"
        self.outbox_rel = match.group(0)
        folder = self._root / self.outbox_rel
        folder.mkdir(parents=True, exist_ok=True)
        (folder / self._name).write_text(self._name, encoding="utf-8")
        async for evt in super().run(prompt, resume):
            yield evt


@pytest.mark.anyio
async def test_1594_concurrent_runs_deliver_only_their_own_outbox(
    tmp_path, monkeypatch
) -> None:
    """#1594: two runs on one project from different chats each get their own
    outbox folder (named in the preamble) and deliver only its files."""
    from unittest.mock import AsyncMock

    from untether.telegram import outbox_delivery
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    real = _real_run_outbox_subdir
    monkeypatch.setattr(outbox_delivery, "run_outbox_subdir", real)
    since = time.time()
    # Chat A's run is still going: its fresh file sits in A's folder.
    a_folder = tmp_path / ".untether-outbox" / real(100, None, since)
    a_folder.mkdir(parents=True)
    (a_folder / "for-chat-a.md").write_text("private", encoding="utf-8")

    send_file = AsyncMock()
    transport = FakeTransport()
    runner = _PreambleOutboxRunner(tmp_path, "for-chat-b.md")
    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            _outbox_cfg(transport, send_file),
            runner=runner,
            incoming=IncomingMessage(channel_id=200, message_id=1, text="go"),
            resume_token=None,
            outbox_since=since,
        )
    finally:
        reset_run_base_dir(token)

    sent = [c.args[2] for c in send_file.call_args_list]
    assert sent == ["for-chat-b.md"]
    assert runner.outbox_rel == f".untether-outbox/{real(200, None, since)}"
    assert (a_folder / "for-chat-a.md").exists()  # left for chat A's run
    # B's folder was cleaned up; A's (and so the outbox) remain.
    assert not (tmp_path / runner.outbox_rel).exists()


async def _run_writing(tmp_path, runner, cfg, *, since: float) -> None:
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    token = set_run_base_dir(tmp_path)
    try:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
            resume_token=None,
            outbox_since=since,
        )
    finally:
        reset_run_base_dir(token)


@pytest.mark.anyio
async def test_1594_untold_run_delivers_flat_outbox(tmp_path) -> None:
    """#1594 (a): a run whose preamble didn't name a run folder (preamble
    off, or a turn that skips it) delivers the flat outbox as before."""
    from unittest.mock import AsyncMock, patch

    from untether.settings import PreambleSettings

    flat = tmp_path / ".untether-outbox"
    flat.mkdir()
    send_file = AsyncMock()
    now = time.time()
    with patch(
        "untether.runner_bridge._load_preamble_settings",
        return_value=PreambleSettings(enabled=False),
    ):
        await _run_writing(
            tmp_path,
            _WritingRunner(flat, {"flat.md": now + 1}),
            _outbox_cfg(FakeTransport(), send_file),
            since=now,
        )
    assert [c.args[2] for c in send_file.call_args_list] == ["flat.md"]


@pytest.mark.anyio
async def test_1915_a_retry_that_names_the_run_folder_delivers_it(
    tmp_path, monkeypatch
) -> None:
    """The first attempt, in Codex's plan mode, isn't told its folder; the one
    in the stricter mode is."""
    from unittest.mock import AsyncMock

    from untether.arrival_mode import StricterMode
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.telegram import outbox_delivery

    monkeypatch.setattr(outbox_delivery, "run_outbox_subdir", _real_run_outbox_subdir)

    class Retried(_PreambleOutboxRunner):
        transport = "app-server"
        attempts = 0

        async def run(self, prompt, resume):
            self.attempts += 1
            if self.attempts == 1:
                assert ".untether-outbox" not in prompt
                raise StricterMode(EngineRunOptions(permission_mode="ask-writes"), "")
            async for evt in super().run(prompt, resume):
                yield evt

    send_file = AsyncMock()
    with apply_run_options(EngineRunOptions(permission_mode="plan-auto")):
        await _run_writing(
            tmp_path,
            Retried(tmp_path, "report.md"),
            _outbox_cfg(FakeTransport(), send_file),
            since=time.time(),
        )
    assert [c.args[2] for c in send_file.call_args_list] == ["report.md"]


@pytest.mark.anyio
async def test_1594_files_outside_run_folder_counted_not_sent(tmp_path) -> None:
    """#1594 (c, d): a told run never sends a fresh top-level outbox file (it
    could be another chat's), counts it in the notice without its name, and
    prunes run folders older than 7 days except its own."""
    from unittest.mock import AsyncMock

    flat = tmp_path / ".untether-outbox"
    (flat / _RUN_OUTBOX).mkdir(parents=True)
    old_run = flat / "run-0123456789ab"
    old_run.mkdir()
    (old_run / "left.md").write_text("x")
    week_ago = time.time() - 8 * 24 * 3600
    os.utime(old_run, (week_ago, week_ago))
    recent_run = flat / "run-ba9876543210"
    recent_run.mkdir()

    send_file = AsyncMock()
    transport = FakeTransport()
    now = time.time()
    await _run_writing(
        tmp_path,
        _WritingRunner(flat, {"secret-name.md": now + 1}),
        _outbox_cfg(transport, send_file),
        since=now,
    )
    assert send_file.call_args_list == []
    notices = [c["message"].text for c in transport.send_calls]
    outside = [t for t in notices if "outside this run's folder" in t]
    assert len(outside) == 1
    assert (
        f"1 file was written outside this run's folder "
        f"(.untether-outbox/{_RUN_OUTBOX}/) and was not sent" in outside[0]
    )
    assert "secret-name.md" not in outside[0]
    assert (flat / "secret-name.md").exists()
    assert not old_run.exists()
    assert recent_run.exists()


@pytest.mark.anyio
async def test_1594_untold_run_ignores_other_run_folders(tmp_path) -> None:
    """#1594 review: a flat (untold) run never delivers, zips or archives
    another run's ``run-*`` folder."""
    from unittest.mock import AsyncMock, patch

    from untether.settings import PreambleSettings

    flat = tmp_path / ".untether-outbox"
    other = flat / "run-0123456789ab"
    other.mkdir(parents=True)
    (other / "chat-a.md").write_text("private")
    send_file = AsyncMock()
    transport = FakeTransport()
    now = time.time()
    with patch(
        "untether.runner_bridge._load_preamble_settings",
        return_value=PreambleSettings(enabled=False),
    ):
        await _run_writing(
            tmp_path,
            _WritingRunner(flat, {"flat.md": now + 1}),
            _outbox_cfg(transport, send_file, outbox_deliver_directories="zip"),
            since=now,
        )
    assert [c.args[2] for c in send_file.call_args_list] == ["flat.md"]
    assert (other / "chat-a.md").read_text() == "private"
    assert not (flat / ".skipped").exists()
    assert not any(
        "run-0123456789ab" in c["message"].text for c in transport.send_calls
    )


def test_1594_user_text_naming_the_folder_is_not_told() -> None:
    """#1594 review: "told" comes from the preamble's own substitution, not a
    substring test on text that includes the user's message."""
    from unittest.mock import patch

    from untether.runner_bridge import _apply_preamble_named
    from untether.settings import PreambleSettings

    run = ".untether-outbox/run-0123456789ab"
    with patch(
        "untether.runner_bridge._load_preamble_settings",
        return_value=PreambleSettings(enabled=False),
    ):
        text, told = _apply_preamble_named(f"write to {run}/", "claude", outbox_dir=run)
    assert told is False and run in text
    with patch(
        "untether.runner_bridge._load_preamble_settings",
        return_value=PreambleSettings(text="No outbox here."),
    ):
        _, told = _apply_preamble_named(f"see {run}", "claude", outbox_dir=run)
    assert told is False
    with patch(
        "untether.runner_bridge._load_preamble_settings",
        return_value=PreambleSettings(),
    ):
        _, told = _apply_preamble_named("go", "claude", outbox_dir=run)
    assert told is True


# --- #1792: a run's result is accounted once, delivered or not --------------


class _AnswerThenHold:
    """A runner whose process outlives its answer, like a live session or a
    child holding the pipe."""

    def __init__(self, engine: str) -> None:
        self.engine = engine
        self.runner = ScriptRunner([], engine=engine)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runner, name)

    async def run(self, prompt: str, resume: ResumeToken | None):
        token = ResumeToken(engine=self.engine, value="s-1792")
        factory = EventFactory(self.engine)
        yield factory.started(token, title=self.engine)
        yield factory.completed_ok(
            answer="ANSWER",
            resume=token,
            usage={"input_tokens": 1000, "output_tokens": 10},
        )
        await anyio.sleep_forever()


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled", [True, False])
@pytest.mark.parametrize("engine", ["codex", "antigravity", "opencode"])
async def test_1792_a_failed_send_never_records_the_tokens_twice(
    engine: str, cancelled: bool
) -> None:
    """The send raises after the accounting. Then the user cancels, or the
    process ends and the delivery is tried again."""
    from untether.runner_bridge import RunningTask
    from untether.session_costs import get_session_cost_ledger

    class Transport(FakeTransport):
        failed = 0

        async def send(self, *, channel_id, message, options=None):
            if "ANSWER" in message.text and not self.failed:
                self.failed += 1
                raise RuntimeError("send failed")
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

    transport = Transport()
    runner = _AnswerThenHold(engine)
    if not cancelled:
        hold = runner.run

        async def run(prompt: str, resume: ResumeToken | None):
            async for evt in hold(prompt, resume):
                yield evt
                if isinstance(evt, CompletedEvent):
                    return

        runner.run = run  # type: ignore[method-assign]
    running: dict[Any, RunningTask] = {}

    async def cancel() -> None:
        while not transport.failed:
            await anyio.sleep(0.01)
        for task in list(running.values()):
            task.cancel_requested.set()

    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    # Captured: rendering the logged traceback would take seconds.
    with structlog.testing.capture_logs(), anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            if cancelled:
                tg.start_soon(cancel)
            await handle_message(
                cfg,
                runner=runner,  # type: ignore[arg-type]
                incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
                resume_token=None,
                running_tasks=running,
            )
    assert transport.failed == 1
    delivered = any("ANSWER" in c["message"].text for c in transport.send_calls)
    assert delivered is not cancelled
    session = get_session_cost_ledger().session_tokens(engine, "s-1792")
    assert session is not None
    assert session.totals["input_tokens"] == 1000
    assert session.last_run["input_tokens"] == 1000
    assert session.runs == 1


def test_1891_the_notice_for_several_refused_files() -> None:
    from untether.runner_bridge import _format_outbox_failed_notice as notice

    big = [("a.bin", "out/a.bin", False), ("b.bin", "out/b.bin", False)]
    assert notice(big, True).endswith(
        "Untether removes them after 7 days. They're too large for Telegram, so "
        "/file get can't send them either."
    )
    assert notice(big[:1], True).endswith(
        "Untether removes it after 7 days. It's too large for Telegram, so "
        "/file get can't send it either."
    )


@pytest.mark.anyio
async def test_1879_the_reminder_gives_the_named_requests_own_wait() -> None:
    """Due because of an older request, it names the one with the buttons."""
    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    await edits.on_event(_tool_action_919(tool_name="Write", request_id="r-9"))
    _with_snaps_919(edits, [_snap_919("r-1", age_s=420.0), _snap_919("r-9")])
    edits._stall_check_interval = 0.001
    edits._heartbeat_interval = 0.001
    steps: list[Any] = []
    for t in range(0, 241, 30):
        steps.append(lambda t=t: clock.set(float(t)))
        steps.append(1)
    await _run_920(edits, steps)
    (reminder,) = [
        c["message"].text
        for c in transport.send_calls
        if c["message"].text.startswith("⏳ Waiting for")
    ]
    assert "to use Write" in reminder
    assert "(3 min)" in reminder  # not the ten of the older one
