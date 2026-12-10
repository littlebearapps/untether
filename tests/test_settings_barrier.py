"""#1265: a prompt waits for the settings commands sent before it in its chat."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from structlog.testing import capture_logs

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners.mock import MockRunner
from untether.runners.run_options import get_run_options
from untether.telegram import settings_barrier
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore
from untether.telegram.types import TelegramIncomingMessage
from untether.transport_runtime import TransportRuntime

pytestmark = pytest.mark.anyio

CHAT = 123


class ModeRecordingRunner(MockRunner):
    """Records the permission mode each run starts with."""

    def __init__(self) -> None:
        super().__init__(engine="claude")
        self.modes: list[str | None] = []

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        options = get_run_options()
        self.modes.append(options.permission_mode if options else None)
        token = ResumeToken(engine=self.engine, value="conv-1")
        yield StartedEvent(engine=self.engine, resume=token, title="t")
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")


def _msg(text: str, message_id: int) -> TelegramIncomingMessage:
    return TelegramIncomingMessage(
        transport="telegram",
        chat_id=CHAT,
        message_id=message_id,
        text=text,
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=CHAT,
        chat_type="private",
    )


async def test_prompt_after_planmode_runs_in_the_new_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue's timeline: `/planmode auto`, then a prompt while the change
    is still on its way (the group admin lookup took ~2.6 s). Before the fix
    the prompt ran in the old mode."""
    original = ChatPrefsStore.set_engine_override

    async def slow_set(self, *args, **kwargs):
        await anyio.sleep(0.5)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", slow_set)
    runner = ModeRecordingRunner()
    transport = FakeTransport()
    state_path = tmp_path / "untether.toml"
    cfg = TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=_empty_projects(),
            config_path=state_path,
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=0.0,
        media_group_debounce_s=0.0,
    )

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/planmode auto", 10)
        await anyio.sleep(0.05)
        yield _msg("hello", 11)
        with anyio.fail_after(5):
            while not runner.modes:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    assert runner.modes == ["auto"]


async def test_wait_before_only_waits_for_earlier_commands() -> None:
    release = anyio.Event()
    order: list[str] = []

    async def command() -> None:
        await release.wait()
        order.append("command")

    async def prompt(message_id: int, label: str) -> None:
        await settings_barrier.wait_before(CHAT, message_id)
        order.append(label)

    async with anyio.create_task_group() as tg:
        settings_barrier.start_soon(tg, CHAT, 20, command)
        tg.start_soon(prompt, 19, "earlier")  # sent before the command
        tg.start_soon(prompt, 21, "later")
        tg.start_soon(settings_barrier.wait_before, CHAT + 1, 99)  # other chat
        await anyio.sleep(0.05)
        assert order == ["earlier"]
        release.set()
    assert order == ["earlier", "command", "later"]
    assert CHAT not in settings_barrier._IN_FLIGHT


async def test_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    stuck = anyio.Event()
    async with anyio.create_task_group() as tg:
        settings_barrier.start_soon(tg, CHAT, 30, stuck.wait)
        with anyio.fail_after(2):
            await settings_barrier.wait_before(CHAT, 31)
        stuck.set()


# ---------------------------------------------------------------------------
# #1539: a typed settings command waits for the ones sent before it, so a bare
# readout (`/model`, `/planmode`, …) shows a change sent just before it.
# ---------------------------------------------------------------------------


def _cfg(tmp_path: Path, runner: MockRunner, transport: FakeTransport):
    return TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=_empty_projects(),
            config_path=tmp_path / "untether.toml",
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=0.0,
        media_group_debounce_s=0.0,
    )


async def test_bare_model_after_model_set_shows_the_new_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = ChatPrefsStore.set_engine_override

    async def slow_set(self, *args, **kwargs):
        await anyio.sleep(0.5)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", slow_set)
    transport = FakeTransport()
    cfg = _cfg(tmp_path, ModeRecordingRunner(), transport)

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/model set claude-new-1", 10)
        await anyio.sleep(0.05)
        yield _msg("/model", 11)
        with anyio.fail_after(5):
            while len(transport.send_calls) < 2:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    texts = [call["message"].text for call in transport.send_calls]
    assert "set to" in texts[0]
    assert "claude-new-1" in texts[1]


async def test_typed_command_waits_for_earlier_ones_and_a_tap_does_not() -> None:
    release = anyio.Event()
    order: list[str] = []

    async def earlier() -> None:
        await release.wait()
        order.append("earlier")

    def record(label: str):
        async def _run() -> None:
            order.append(label)

        return _run

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            # Typed too: it must not wait on itself or on the later ones.
            settings_barrier.start_soon(tg, CHAT, 20, earlier, wait=True)
            settings_barrier.start_soon(tg, CHAT, 21, record("typed"), wait=True)
            settings_barrier.Guarded(tg, CHAT, 22).start_soon(record("tap"))
            await anyio.sleep(0.05)
            assert order == ["tap"]
            release.set()
    assert order == ["tap", "earlier", "typed"]
    assert CHAT not in settings_barrier._IN_FLIGHT
    waits = [e for e in logs if e["event"] == "command.settings_wait"]
    assert [w["commands"] for w in waits] == [1]


async def test_typed_config_waits_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    original = settings_barrier.wait_before

    async def counting(chat_id: int, message_id: int, **kwargs) -> None:
        calls.append(message_id)
        await original(chat_id, message_id, **kwargs)

    monkeypatch.setattr(settings_barrier, "wait_before", counting)
    transport = FakeTransport()
    cfg = _cfg(tmp_path, ModeRecordingRunner(), transport)

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/config", 10)
        with anyio.fail_after(5):
            while not transport.send_calls:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    assert calls == [10]


def test_continue_is_not_a_settings_command() -> None:
    # #1265: /continue runs inline in the update loop and never waits.
    assert "continue" not in settings_barrier.SETTINGS_COMMANDS
