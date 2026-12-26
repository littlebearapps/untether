"""#1265: a prompt waits for the settings commands sent before it in its chat."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from structlog.testing import capture_logs

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from untether.config import ProjectConfig, ProjectsConfig
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners.mock import MockRunner
from untether.runners.run_options import get_run_options
from untether.settings import TelegramFilesSettings, TelegramTopicsSettings
from untether.telegram import settings_barrier
from untether.telegram.api_models import File
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import (
    TelegramCallbackQuery,
    TelegramDocument,
    TelegramIncomingMessage,
)
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import get_run_base_dir, get_run_channel_id

pytestmark = pytest.mark.anyio

CHAT = 123


class ModeRecordingRunner(MockRunner):
    """Records the permission mode and directory each run starts with."""

    def __init__(self) -> None:
        super().__init__(engine="claude")
        self.modes: list[str | None] = []
        self.directories: dict[int | None, Path | None] = {}

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        options = get_run_options()
        self.modes.append(options.permission_mode if options else None)
        self.directories[get_run_channel_id()] = get_run_base_dir()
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


def _cfg(
    tmp_path: Path,
    runner: MockRunner,
    transport: FakeTransport,
    projects: ProjectsConfig | None = None,
):
    return TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=projects or _empty_projects(),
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


def _hold_write(monkeypatch: pytest.MonkeyPatch, store, method: str) -> anyio.Event:
    """Hold a real settings write until the next update has been handled."""
    original = getattr(store, method)
    release = anyio.Event()

    async def slow_set(self, *args, **kwargs):
        await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(store, method, slow_set)
    return release


def _assert_one_drop(transport: FakeTransport, command: str) -> None:
    notice = f"Dropped 1 message sent just before {command}"
    assert sum(notice in call["message"].text for call in transport.send_calls) == 1


@pytest.fixture
def projects(tmp_path: Path) -> ProjectsConfig:
    entries = {}
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
        entries[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
    return ProjectsConfig(entries, "alpha")


@pytest.mark.parametrize(
    ("prompt", "delay", "project"),
    [("hello", 0.0, "beta"), ("hello", 0.1, "beta"), ("/alpha hello", 0.0, "alpha")],
)
async def test_prompt_after_ctx_set_runs_in_the_right_directory(
    tmp_path: Path,
    projects: ProjectsConfig,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    delay: float,
    project: str,
) -> None:
    """#1804: /ctx can finish either before or after the prompt is dispatched."""
    release_ctx = _hold_write(monkeypatch, ChatPrefsStore, "set_context")
    runner = ModeRecordingRunner()
    cfg = _cfg(tmp_path, runner, FakeTransport(), projects)
    cfg.forward_coalesce_s = delay

    async def poller(_cfg: TelegramBridgeConfig):
        with anyio.fail_after(5):
            yield _msg("/ctx set beta", 10)
            yield _msg(prompt, 11)
            if not delay:
                # The settings change must not hold the update loop or another chat.
                yield replace(_msg("other", 12), chat_id=CHAT + 1, sender_id=CHAT + 1)
                while CHAT + 1 not in runner.directories:
                    await anyio.sleep(0.01)
                assert runner.directories == {CHAT + 1: tmp_path / "alpha"}
            release_ctx.set()
            while CHAT not in runner.directories:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    assert runner.directories[CHAT] == tmp_path / project


@pytest.mark.parametrize("command", ["/new", "/cancel"])
async def test_dropped_directive_does_not_change_topic(
    tmp_path: Path,
    projects: ProjectsConfig,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    release_ctx = _hold_write(monkeypatch, TopicStateStore, "set_context")
    runner = ModeRecordingRunner()
    transport = FakeTransport()
    cfg = _cfg(tmp_path, runner, transport, projects)
    cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")

    def topic(text: str, message_id: int) -> TelegramIncomingMessage:
        return replace(
            _msg(text, message_id),
            thread_id=22,
            is_forum=True,
            is_topic_message=True,
            chat_type="supergroup",
        )

    async def poller(_cfg: TelegramBridgeConfig):
        yield topic("/ctx set beta", 10)
        yield topic("/alpha hello", 11)
        await anyio.wait_all_tasks_blocked()
        yield topic(command, 12)
        await anyio.wait_all_tasks_blocked()
        release_ctx.set()
        await anyio.wait_all_tasks_blocked()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    context = await store.get_context(CHAT, 22)
    assert context is not None and context.project == "beta"
    assert not runner.modes
    _assert_one_drop(transport, command)


def _upload_cfg(
    tmp_path: Path, runner: ModeRecordingRunner, transport: FakeTransport
) -> TelegramBridgeConfig:
    class UploadBot(FakeBot):
        async def get_file(self, file_id: str) -> File:
            return File(file_path="files/hello.txt")

        async def download_file(self, file_path: str) -> bytes:
            return b"hello"

    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig({"here": project}, "here"))
    cfg.bot = UploadBot()
    cfg.session_mode = "chat"
    cfg.files = TelegramFilesSettings(
        enabled=True, auto_put=True, auto_put_mode="prompt"
    )
    return cfg


def _upload(media_group_id: str | None) -> TelegramIncomingMessage:
    doc = TelegramDocument("doc", "hello.txt", "text/plain", 5, {})
    return replace(_msg("read this", 11), document=doc, media_group_id=media_group_id)


@pytest.mark.parametrize(
    "message",
    [_msg("hello", 11), _upload(None), _upload("album")],
    ids=["text", "document", "album"],
)
async def test_wait_is_bounded_across_resolution_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: TelegramIncomingMessage
) -> None:
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.05)
    release_ctx = _hold_write(monkeypatch, ChatPrefsStore, "set_context")
    runner = ModeRecordingRunner()
    cfg = _upload_cfg(tmp_path, runner, FakeTransport())

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield message
        while not runner.modes:
            await anyio.sleep(0.01)
        release_ctx.set()

    with capture_logs() as logs, anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    waits = [e for e in logs if e["event"] == "prompt.settings_wait"]
    assert len(waits) == 1 and waits[0]["timed_out"]


@pytest.mark.parametrize("media_group_id", [None, "album"])
async def test_upload_waits_for_menu_tap_during_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, media_group_id: str | None
) -> None:
    """A tap on an older /config menu can arrive after context resolution."""
    runner = ModeRecordingRunner()
    cfg = _upload_cfg(tmp_path, runner, FakeTransport())
    release_mode = _hold_write(monkeypatch, ChatPrefsStore, "set_engine_override")
    downloading, downloaded = anyio.Event(), anyio.Event()

    async def download_file(file_path: str) -> bytes:
        downloading.set()
        await downloaded.wait()
        return b"hello"

    monkeypatch.setattr(cfg.bot, "download_file", download_file)

    async def poller(_cfg: TelegramBridgeConfig):
        yield _upload(media_group_id)
        await downloading.wait()
        yield TelegramCallbackQuery(
            transport="telegram",
            chat_id=CHAT,
            message_id=10,
            callback_query_id="tap",
            data="config:pm:auto",
            sender_id=CHAT,
        )
        downloaded.set()
        await anyio.wait_all_tasks_blocked()
        assert (tmp_path / "incoming" / "hello.txt").exists()
        release_mode.set()
        while not runner.modes:
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert runner.modes == ["auto"]


@pytest.mark.parametrize("command", ["/new", "/cancel"])
@pytest.mark.parametrize("media_group_id", [None, "album"])
async def test_drop_upload_waiting_for_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    media_group_id: str | None,
) -> None:
    """#1804: cancellation still reaches a caption waiting before the file save."""
    runner = ModeRecordingRunner()
    transport = FakeTransport()
    cfg = _upload_cfg(tmp_path, runner, transport)
    release_ctx = _hold_write(monkeypatch, ChatPrefsStore, "set_context")

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield _upload(media_group_id)
        await anyio.wait_all_tasks_blocked()
        yield _msg(command, 12)
        await anyio.wait_all_tasks_blocked()
        release_ctx.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert not (tmp_path / "incoming" / "hello.txt").exists()
    assert not runner.directories
    _assert_one_drop(transport, command)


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
