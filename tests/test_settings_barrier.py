"""#1265: a prompt waits for the settings commands sent before it in its chat."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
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
from untether.telegram import arrival_order, settings_barrier
from untether.telegram.api_models import File
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.types import (
    TelegramDocument,
    TelegramIncomingMessage,
    TelegramVoice,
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


@pytest.fixture
def release_ctx(monkeypatch: pytest.MonkeyPatch) -> anyio.Event:
    """Hold a real /ctx write until the next message has been handled."""
    original = ChatPrefsStore.set_context
    release = anyio.Event()

    async def slow_set(self, *args, **kwargs):
        await release.wait()
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_context", slow_set)
    return release


@pytest.mark.parametrize(
    ("prompt", "delay", "project"),
    [("hello", 0.0, "beta"), ("hello", 0.1, "beta"), ("/alpha hello", 0.0, "alpha")],
)
async def test_prompt_after_ctx_set_runs_in_the_right_directory(
    tmp_path: Path,
    release_ctx: anyio.Event,
    prompt: str,
    delay: float,
    project: str,
) -> None:
    """#1804: /ctx can finish either before or after the prompt is dispatched."""
    projects = {}
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
        projects[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
    runner = ModeRecordingRunner()
    cfg = _cfg(tmp_path, runner, FakeTransport(), ProjectsConfig(projects, "alpha"))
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
@pytest.mark.parametrize(
    ("caption", "media_group_id"),
    [
        ("read this", None),
        ("read this", "album"),
        ("", None),
        ("", "album"),
        ("/file put kept", "album"),
    ],
)
async def test_drop_upload_waiting_for_settings(
    tmp_path: Path,
    release_ctx: anyio.Event,
    command: str,
    caption: str,
    media_group_id: str | None,
) -> None:
    """#1804: cancellation still reaches an upload waiting before the file save."""

    class UploadBot(FakeBot):
        async def get_file(self, file_id: str) -> File:
            return File(file_path="files/hello.txt")

        async def download_file(self, file_path: str) -> bytes:
            return b"hello"

    runner = ModeRecordingRunner()
    transport = FakeTransport()
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig({"here": project}, "here"))
    cfg.bot = UploadBot()
    cfg.session_mode = "chat"
    cfg.files = TelegramFilesSettings(
        enabled=True, auto_put=True, auto_put_mode="prompt"
    )
    doc = TelegramDocument("doc", "hello.txt", "text/plain", 5, {})

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield replace(_msg(caption, 11), document=doc, media_group_id=media_group_id)
        await anyio.wait_all_tasks_blocked()
        yield _msg(command, 12)
        await anyio.wait_all_tasks_blocked()
        release_ctx.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert not list(tmp_path.rglob("hello*.txt"))
    assert not runner.directories
    assert any(
        f"Dropped 1 message sent just before {command}" in call["message"].text
        for call in transport.send_calls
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
        self.waiting: list[bool] = []  # a plan card in the chat is on hold

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        cwd = get_run_base_dir()
        assert cwd is not None
        self.ran.append((prompt.rsplit("\n", 1)[-1], cwd.name))
        self.waiting.append(arrival_order.message_waiting(CHAT, None))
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


@pytest.mark.parametrize("group", [None, "album"])
async def test_1804_an_upload_after_ctx_set_goes_to_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str | None
) -> None:
    upload = replace(_msg("read this", 11), document=DOC, media_group_id=group)
    runner = await _ctx_then(tmp_path, monkeypatch, [_msg("/ctx set beta", 10), upload])
    assert [folder for _, folder in runner.ran] == ["beta"]
    # Its run can go on for hours: it has its place, so it holds no plan card.
    assert runner.waiting == [False]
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
    (project,) = frozen
    # None: the chat's own project, looked up when it fires.
    assert project in ({"beta"} if "set" in first else {"alpha", None})


@pytest.mark.parametrize("command", ["/new", "/cancel", None])
async def test_1804_drop_an_at_waiting_for_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_ctx: anyio.Event,
    command: str | None,
) -> None:
    from untether.telegram.commands import at

    scheduled: list[str] = []

    def spy(_chat: Any, _thread: Any, _delay: Any, prompt: str, **_: Any) -> str:
        scheduled.append(prompt)
        return "at_1"

    monkeypatch.setattr(at, "schedule_delayed_run", spy)
    transport = FakeTransport()
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(
        tmp_path,
        ModeRecordingRunner(),
        transport,
        ProjectsConfig({"here": project}, "here"),
    )
    cfg.session_mode = "chat"

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield _msg("/at 60s go", 11)
        await anyio.wait_all_tasks_blocked()
        if command:
            yield _msg(command, 12)
            await anyio.wait_all_tasks_blocked()
        release_ctx.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    texts = [call["message"].text for call in transport.send_calls]
    dropped = any(f"Dropped 1 message sent just before {command}" in t for t in texts)
    assert dropped is (command is not None)
    assert scheduled == ([] if command else ["go"])


# --- /listen decides about the messages sent after it (#1875) ---------------------


class ListenChat:
    """`/listen <mode>` is held until ``release``; prompts that ran, in order."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release, self.held = anyio.Event(), anyio.Event()
        self.prompts: list[str] = []
        chat = self

        class Runner(ModeRecordingRunner):
            async def run(
                self, prompt: str, resume: ResumeToken | None
            ) -> AsyncIterator[UntetherEvent]:
                chat.prompts.append(prompt.rsplit("\n", 1)[-1])
                async for event in super().run(prompt, resume):
                    yield event

        self.cfg = _cfg(tmp_path, Runner(), FakeTransport())
        self.prefs = shared_prefs_store(tmp_path / "untether.toml")
        original = ChatPrefsStore.set_listen_mode

        async def held_set(store: ChatPrefsStore, *args: Any) -> None:
            self.held.set()
            await self.release.wait()
            await original(store, *args)

        self.set_now = partial(original, self.prefs, CHAT)
        monkeypatch.setattr(ChatPrefsStore, "set_listen_mode", held_set)

    async def drive(self, *steps: Any) -> None:
        async def poller(_cfg: TelegramBridgeConfig):
            for step in steps:
                if callable(step):
                    await step()
                else:
                    yield step
            self.release.set()
            await anyio.sleep(0.2)

        with anyio.fail_after(10):
            await telegram_loop.run_main_loop(self.cfg, poller)


@pytest.fixture
def listen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ListenChat:
    return ListenChat(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("before", "command", "ran"),
    [
        ("mentions", "/listen all", ["after", "and one more"]),
        ("mentions", "/trigger all", ["after", "and one more"]),
        ("mentions", "/listen clear", ["after", "and one more"]),
        ("all", "/listen mentions", ["sent before"]),
        ("mentions", "/listen show", []),
    ],
)
async def test_listen_counts_for_the_messages_after_it(
    listen: ListenChat, before: str, command: str, ran: list[str]
) -> None:
    await listen.set_now(before)
    await listen.drive(
        _msg("sent before", 9),
        partial(anyio.sleep, 0.1),
        _msg(command, 10),
        _msg("after", 11),
        partial(anyio.sleep, 0.1),
        _msg("and one more", 12),
    )
    assert listen.prompts == ran
    assert settings_barrier._IN_FLIGHT == {} and not settings_barrier._LISTEN


async def test_a_waiting_listen_holds_nothing_else(listen: ListenChat) -> None:
    """Not the update loop, and no other chat."""
    await listen.set_now("mentions")

    async def others_ran() -> None:
        with anyio.fail_after(5):
            while len(listen.prompts) < 1 or not any(
                "nothing" in call["message"].text
                for call in listen.cfg.exec_cfg.transport.send_calls  # type: ignore[attr-defined]
            ):
                await anyio.sleep(0.01)
        assert not listen.release.is_set()
        assert listen.prompts == ["elsewhere"]

    await listen.drive(
        _msg("/listen all", 10),
        listen.held.wait,
        _msg("here", 11),
        replace(_msg("elsewhere", 12), chat_id=CHAT + 1, sender_id=CHAT + 1),
        replace(_msg("/cancel", 13), chat_id=CHAT + 2, sender_id=CHAT + 2),
        others_ran,
    )
    assert listen.prompts == ["elsewhere", "here"]


async def test_ignored_messages_wait_for_no_other_setting(
    listen: ListenChat, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def held(*_: Any, **__: Any) -> None:
        listen.held.set()
        await listen.release.wait()

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", held)
    await listen.set_now("mentions")
    with capture_logs() as logs:
        await listen.drive(
            _msg("/planmode on", 10),
            listen.held.wait,
            _msg("chatter", 11),
            partial(anyio.sleep, 0.1),
        )
    assert listen.prompts == []
    assert not [e for e in logs if e["event"] == "prompt.settings_wait"]


@pytest.mark.parametrize("command", ["/listen all", "/listen mentions"])
async def test_listen_and_an_album_or_a_voice_note(
    listen: ListenChat, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    counts = command.endswith("all")
    await listen.set_now("mentions" if counts else "all")
    heard: list[int] = []

    async def transcribe(*, msg: TelegramIncomingMessage, **_: Any) -> None:
        heard.append(msg.message_id)

    async def album(_cfg: Any, messages: list[Any], *_: Any, **__: Any) -> None:
        heard.append(messages[0].message_id)

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    monkeypatch.setattr(telegram_loop, "handle_media_group", album)
    listen.cfg.files = TelegramFilesSettings(enabled=True)
    doc = TelegramDocument("doc", "hello.txt", "text/plain", 5, {})
    voice = TelegramVoice("v", "audio/ogg", 1, 1, {})
    await listen.drive(
        _msg(command, 10),
        listen.held.wait,
        replace(_msg("read this", 11), document=doc, media_group_id="album"),
        replace(_msg("", 12), voice=voice),
        partial(anyio.sleep, 0.2),
    )
    assert sorted(heard) == ([11, 12] if counts else [])
