"""#1265: a prompt waits for the settings commands sent before it in its chat."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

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
from untether.settings import TelegramFilesSettings
from untether.telegram import settings_barrier
from untether.telegram.api_models import File
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore
from untether.telegram.types import (
    TelegramDocument,
    TelegramIncomingMessage,
    TelegramVoice,
)
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import get_run_base_dir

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


# ── #1804: the project too, not only the settings ──────────────────────────


class ProjectRecordingRunner(MockRunner):
    """Records the folder each prompt runs in."""

    def __init__(self) -> None:
        super().__init__(engine="codex")
        self.ran: list[tuple[str, str]] = []

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        cwd = get_run_base_dir()
        assert cwd is not None
        self.ran.append((prompt.rsplit("\n", 1)[-1], cwd.name))
        token = ResumeToken(engine=self.engine, value="conv-1")
        yield StartedEvent(engine=self.engine, resume=token, title="t")
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")


class _UploadBot(FakeBot):
    async def get_file(self, file_id: str) -> File | None:
        return File(file_path="files/hello.txt")

    async def download_file(self, file_path: str) -> bytes | None:
        return b"hello"


async def _ctx_then(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    updates: list[TelegramIncomingMessage],
    *,
    coalesce_s: float = 0.0,
) -> ProjectRecordingRunner:
    """``/ctx set`` takes 0.4 s to land, as behind other commands."""
    original = ChatPrefsStore.set_context

    async def slow_set(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await anyio.sleep(0.4)
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_context", slow_set)
    projects = {}
    for alias in ("alpha", "beta"):
        (tmp_path / alias).mkdir()
        projects[alias] = ProjectConfig(
            alias=alias, path=tmp_path / alias, worktrees_dir=Path(".w")
        )
    runner = ProjectRecordingRunner()
    cfg = TelegramBridgeConfig(
        bot=_UploadBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=ProjectsConfig(projects=projects, default_project="alpha"),
            config_path=tmp_path / "untether.toml",
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=FakeTransport(), presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=coalesce_s,
        media_group_debounce_s=0.0,
        files=TelegramFilesSettings(enabled=True, auto_put_mode="prompt"),
    )

    async def poller(_cfg: TelegramBridgeConfig):
        for update in updates:
            yield update
        with anyio.fail_after(5):
            while not runner.ran:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    return runner


DOC = TelegramDocument(
    file_id="d",
    file_name="hello.txt",
    mime_type="text/plain",
    file_size=5,
    raw={"file_id": "d"},
)


@pytest.mark.parametrize("coalesce_s", [0.0, 0.1, 0.7])
async def test_1804_a_prompt_after_ctx_set_runs_in_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, coalesce_s: float
) -> None:
    """With 0.7 s the command lands during the forward window, so nothing is
    left to wait for when the prompt is dispatched."""
    runner = await _ctx_then(
        tmp_path,
        monkeypatch,
        [_msg("/ctx set beta", 10), _msg("hello", 11)],
        coalesce_s=coalesce_s,
    )
    assert runner.ran == [("hello", "beta")]


@pytest.mark.parametrize("group", [None, "album"])
async def test_1804_an_upload_after_ctx_set_goes_to_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str | None
) -> None:
    upload = replace(_msg("read this", 11), document=DOC, media_group_id=group)
    runner = await _ctx_then(tmp_path, monkeypatch, [_msg("/ctx set beta", 10), upload])
    assert [folder for _, folder in runner.ran] == ["beta"]
    assert list((tmp_path / "beta").rglob("hello*.txt"))
    assert not list((tmp_path / "alpha").rglob("hello*.txt"))


async def test_1804_a_voice_note_after_ctx_set_runs_in_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def transcribe(**_: Any) -> str:
        return "hello"

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    voice = replace(_msg("", 11), voice=TelegramVoice("v", None, None, None, {}))
    runner = await _ctx_then(tmp_path, monkeypatch, [_msg("/ctx set beta", 10), voice])
    assert [folder for _, folder in runner.ran] == ["beta"]


async def test_1804_a_ctx_set_sent_after_the_prompt_does_not_move_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = await _ctx_then(
        tmp_path, monkeypatch, [_msg("hello", 10), _msg("/ctx set beta", 11)]
    )
    assert runner.ran == [("hello", "alpha")]


@pytest.mark.parametrize("first", ["/ctx set beta", "/ctx"])
async def test_1804_at_after_ctx_set_freezes_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    from untether.telegram.commands import at

    frozen: list[str | None] = []
    real = at.schedule_delayed_run

    def spy(*args: Any, **kwargs: Any) -> Any:
        context = kwargs.get("context")
        frozen.append(context.project if context is not None else None)
        return real(*args, **kwargs)

    monkeypatch.setattr(at, "schedule_delayed_run", spy)

    # The run itself would start in a minute; "hello" ends the loop.
    await _ctx_then(
        tmp_path,
        monkeypatch,
        [_msg(first, 10), _msg("/at 60s go", 11), _msg("hello", 12)],
    )
    assert frozen == ["beta" if "set" in first else None]  # the chat's default
