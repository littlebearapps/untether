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
from untether.context import RunContext
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners.mock import MockRunner
from untether.runners.run_options import get_run_options
from untether.settings import TelegramFilesSettings, TelegramTopicsSettings
from untether.telegram import arrival_order, settings_barrier
from untether.telegram.api_models import ChatMember, File
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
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


class _AlbumBot(FakeBot):
    async def get_file(self, file_id: str) -> File:
        return File(file_path=f"files/{file_id}")

    async def download_file(self, file_path: str) -> bytes:
        return b"hello"


def _part(album: str, message_id: int, caption: str = "") -> TelegramIncomingMessage:
    name = f"{album}{message_id}.txt"
    doc = TelegramDocument(name, name, "text/plain", 5, {})
    return replace(_msg(caption, message_id), document=doc, media_group_id=album)


async def _albums(
    tmp_path: Path, updates: list[Any], *, topics: bool = False, listen: str = "all"
) -> tuple[list[str], list[str], list[str]]:
    """Feed *updates* (a number: wait so long) with a 0.2 s album window; the
    files saved, the prompts run and what the bot sent."""
    transport = FakeTransport()
    prompts: list[str] = []

    class Runner(ModeRecordingRunner):
        async def run(self, prompt, resume):
            prompts.append(prompt)
            async for event in super().run(prompt, resume):
                yield event

    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(tmp_path, Runner(), transport, ProjectsConfig({"here": project}, "here"))
    cfg.bot = _AlbumBot()
    cfg.session_mode = "chat"
    cfg.media_group_debounce_s = 0.2
    cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
    if topics:
        cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")
        store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
        for thread in (7, 8):
            await store.set_context(CHAT, thread, RunContext(project="here"))
    if listen == "mentions":
        prefs = ChatPrefsStore(tmp_path / "telegram_chat_prefs_state.json")
        await prefs.set_listen_mode(CHAT, "mentions")

    async def poller(_cfg: TelegramBridgeConfig):
        for update in updates:
            if isinstance(update, float):
                await anyio.sleep(update)
            else:
                yield update
        await anyio.sleep(0.5)

    with anyio.fail_after(10):
        await telegram_loop.run_main_loop(cfg, poller)
    saved = sorted(path.name for path in tmp_path.rglob("*.txt"))
    return saved, prompts, [c["message"].text for c in transport.send_calls]


@pytest.mark.parametrize("command", ["/new", "/cancel"])
@pytest.mark.parametrize("caption", ["read this", ""])
@pytest.mark.parametrize("topic", [False, True])
async def test_1872_drop_an_album_still_being_collected(
    tmp_path: Path, command: str, caption: str, topic: bool
) -> None:
    """Parts that come after the command go with it, in the window or later;
    an album sent after the command runs."""
    updates: list[Any] = [
        _part("old", 11, caption),
        _msg(command, 12),
        _part("old", 13),
        0.4,
        _part("old", 14),
        _part("next", 15, "read these"),
        _part("next", 16),
    ]
    if topic:
        updates = [
            u
            if isinstance(u, float)
            else replace(
                u,
                chat_type="supergroup",
                thread_id=7,
                is_topic_message=True,
                is_forum=True,
            )
            for u in updates
        ]
    saved, prompts, sent = await _albums(tmp_path, updates, topics=topic)
    assert [name.rsplit("_")[-1] for name in saved] == ["next15.txt", "next16.txt"]
    assert len(prompts) == 1 and "read these" in prompts[0]
    notices = [text for text in sent if "Dropped" in text]
    assert len(notices) == 1
    assert f"Dropped 1 message sent just before {command}" in notices[0]
    assert not any("nothing running" in text for text in sent)


@pytest.mark.parametrize("command", ["/new", "/cancel"])
async def test_1872_a_voice_note_in_between_does_not_save_the_album(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The album's window runs on during the transcription."""

    async def transcribe(**_: Any) -> None:
        await anyio.sleep(0.5)

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    voice = replace(_msg("", 12), voice=TelegramVoice("v", None, None, None, {}))
    saved, prompts, sent = await _albums(
        tmp_path, [_part("old", 11, "read this"), voice, _msg(command, 13)]
    )
    assert saved == [] and prompts == []
    # One for the album, one for the voice note (#1894).
    assert len([text for text in sent if "Dropped 1 message" in text]) == 2
    assert not any("nothing running" in text for text in sent)


async def test_1872_a_caption_is_not_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behind a voice note, an album captioned ``/new`` dropped the one before."""

    async def transcribe(**_: Any) -> None:
        await anyio.sleep(0.1)

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    voice = replace(_msg("", 12), voice=TelegramVoice("v", None, None, None, {}))
    saved, _, sent = await _albums(
        tmp_path, [_part("old", 11, "read this"), voice, _part("next", 13, "/new")]
    )
    assert any("old11" in name for name in saved)
    assert not any("Dropped" in text for text in sent)


async def test_1872_only_the_senders_own_album_in_that_topic_is_dropped(
    tmp_path: Path,
) -> None:
    here = {
        "chat_type": "supergroup",
        "is_topic_message": True,
        "is_forum": True,
        "thread_id": 7,
    }
    saved, prompts, _ = await _albums(
        tmp_path,
        [
            replace(_part("side", 11, "side"), **{**here, "thread_id": 8}),
            replace(_part("bob", 12, "bob"), **here, sender_id=999),
            replace(_part("own", 13, "own"), **here),
            replace(_msg("/cancel", 14), **here),
        ],
        topics=True,
    )
    assert len(saved) == 2 and not any("own" in name for name in saved)
    assert len(prompts) == 2


@pytest.mark.parametrize(("command", "kept"), [("/cancel", True), ("/new", False)])
async def test_1872_a_cancel_of_one_card_leaves_the_album(
    tmp_path: Path, command: str, kept: bool
) -> None:
    saved, prompts, sent = await _albums(
        tmp_path,
        [
            _part("own", 11, "read this"),
            replace(_msg(command, 12), reply_to_message_id=5),
        ],
    )
    assert bool(saved) is bool(prompts) is kept
    assert any("Dropped" in text for text in sent) is not kept


async def test_1872_an_album_not_meant_for_the_bot_is_not_mentioned(
    tmp_path: Path,
) -> None:
    group = {"chat_type": "supergroup"}
    saved, prompts, sent = await _albums(
        tmp_path,
        [
            replace(_part("own", 11, "hi"), **group),
            replace(_msg("/cancel", 12), **group),
        ],
        listen="mentions",
    )
    assert saved == [] and prompts == []
    assert [text for text in sent if "Dropped" in text or "nothing" in text] == [
        "nothing running in this chat."
    ]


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
    # It waits for them (#1887); nothing waits for it.
    assert "continue" not in settings_barrier.SETTINGS_COMMANDS


# ── #1887: /continue waits for them too ────────────────────────────────────


class ContinueRunner(ModeRecordingRunner):
    """Records each run's prompt and resume token as well."""

    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []
        self.resumes: list[ResumeToken | None] = []

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        self.prompts.append(prompt.rsplit("\n", 1)[-1])
        self.resumes.append(resume)
        async for event in super().run(prompt, resume):
            yield event


async def test_1887_continue_runs_in_the_mode_set_just_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two settings commands still on their way, then two /continue: the
    update loop goes on, and both run in the new mode, in the order sent."""
    original = ChatPrefsStore.set_engine_override
    release = anyio.Event()

    async def slow_set(self, *args, **kwargs):
        await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", slow_set)
    runner = ContinueRunner()
    cfg = _cfg(tmp_path, runner, FakeTransport())

    async def poller(_cfg: TelegramBridgeConfig):
        with anyio.fail_after(5):
            yield _msg("/model set opus", 10)
            yield _msg("/planmode on", 11)
            yield _msg("/continue first", 12)
            yield _msg("/continue second", 13)
            yield replace(_msg("other", 15), chat_id=CHAT + 1, sender_id=CHAT + 1)
            while CHAT + 1 not in runner.directories:
                await anyio.sleep(0.01)
            assert runner.prompts == ["other"]
            release.set()
            while len(runner.prompts) < 3:
                await anyio.sleep(0.01)

    await telegram_loop.run_main_loop(cfg, poller)
    assert runner.prompts == ["other", "first", "second"]
    assert runner.modes == [None, "plan", "plan"]
    continued = [r is not None and r.is_continue for r in runner.resumes]
    assert continued == [False, True, True]


async def test_1887_continue_after_ctx_set_runs_in_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = await _ctx_then(
        tmp_path, monkeypatch, [_msg("/ctx set beta", 10), _msg("/continue go", 11)]
    )
    assert runner.ran == [("go", "beta")]


async def test_1887_continue_does_not_run_when_the_settings_take_too_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_ctx: anyio.Event
) -> None:
    """It would run in the old project, or the old mode."""
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    runner = ContinueRunner()
    transport = FakeTransport()
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig({"here": project}, "here"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield _msg("/continue too soon", 11)
        await anyio.sleep(0.3)
        release_ctx.set()
        yield _msg("/continue again", 12)
        while not runner.prompts:
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert runner.prompts == ["again"]
    (said,) = [
        call
        for call in transport.send_calls
        if "so this message wasn't handled. Send it again" in call["message"].text
    ]
    assert said["options"].reply_to.message_id == 11


@pytest.mark.parametrize("command", ["/new", "/cancel"])
async def test_1887_drop_a_continue_waiting_for_settings(
    tmp_path: Path, release_ctx: anyio.Event, command: str
) -> None:
    runner = ContinueRunner()
    transport = FakeTransport()
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig({"here": project}, "here"))
    cfg.session_mode = "chat"

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set here", 10)
        yield _msg("/continue go", 11)
        yield _msg(command, 12)
        await anyio.wait_all_tasks_blocked()
        release_ctx.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert runner.prompts == []
    assert any(
        f"Dropped 1 message sent just before {command}" in call["message"].text
        for call in transport.send_calls
    )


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
    beta_engine: str | None = None,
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
            alias=alias,
            path=tmp_path / alias,
            worktrees_dir=Path(".w"),
            default_engine=beta_engine if alias == "beta" else None,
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
async def test_1296_planmode_after_ctx_set_is_for_the_new_projects_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Sent at once: it waits for the project, and looks up the engine then."""
    from untether.telegram.commands import planmode

    asked: list[str] = []
    real = planmode._handle_codex

    async def codex(*args: Any) -> Any:
        asked.append("codex")
        return await real(*args)

    monkeypatch.setattr(planmode, "_handle_codex", codex)
    await _ctx_then(
        tmp_path,
        monkeypatch,
        [_msg(first, 10), _msg("/planmode on", 11), _msg("/alpha hello", 12)],
        beta_engine="claude",
    )
    prefs = shared_prefs_store(tmp_path / "untether.toml")
    stored = await prefs.get_engine_override(CHAT, "claude")
    if "set" in first:
        assert stored is not None and stored.permission_mode == "plan" and not asked
    else:
        assert stored is None and asked == ["codex"]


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
        # One conversation: stateless runs start side by side, in no set order.
        self.cfg.session_mode = "chat"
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
    assert settings_barrier._IN_FLIGHT == {} and not settings_barrier._COMMANDS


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


@pytest.mark.parametrize("command", ["/cancel", "/new"])
async def test_1894_drop_a_prompt_waiting_for_listen(
    listen: ListenChat, command: str
) -> None:
    """It ran when the setting landed, after the ``/cancel``."""
    await listen.set_now("mentions")
    await listen.drive(
        _msg("/listen all", 10),
        listen.held.wait,
        _msg("dropped", 11),
        partial(anyio.sleep, 0.1),  # it waits for the setting by now
        _msg(command, 12),
        _msg("sent after", 13),
        partial(anyio.sleep, 0.1),
    )
    assert listen.prompts == ["sent after"]
    sent = [c["message"].text for c in listen.cfg.exec_cfg.transport.send_calls]  # type: ignore[attr-defined]
    (notice,) = [text for text in sent if "Dropped" in text]
    assert f"Dropped 1 message sent just before {command}" in notice
    assert not any("nothing running" in text for text in sent)


@pytest.mark.parametrize("command", ["/cancel", "/new", None])
async def test_1872_drop_an_album_waiting_for_listen(
    listen: ListenChat, monkeypatch: pytest.MonkeyPatch, command: str | None
) -> None:
    """The album is complete, but `/listen all` hasn't landed. Another part that
    comes in meanwhile belongs to it."""
    await listen.set_now("mentions")
    ran: list[list[int]] = []

    async def album(_cfg: Any, messages: list[Any], *_: Any, **__: Any) -> None:
        ran.append([message.message_id for message in messages])

    monkeypatch.setattr(telegram_loop, "handle_media_group", album)
    listen.cfg.files = TelegramFilesSettings(enabled=True)
    doc = TelegramDocument("doc", "hello.txt", "text/plain", 5, {})
    part = replace(_msg("", 11), document=doc, media_group_id="album")
    await listen.drive(
        _msg("/listen all", 10),
        listen.held.wait,
        part,
        partial(anyio.sleep, 0.1),  # its window is over
        *([_msg(command, 13)] if command else []),
        replace(part, message_id=12),
        partial(anyio.sleep, 0.1),
    )
    sent = [c["message"].text for c in listen.cfg.exec_cfg.transport.send_calls]  # type: ignore[attr-defined]
    dropped = [t for t in sent if f"sent just before {command}" in t]
    assert ran == ([] if command else [[11, 12]])
    assert len(dropped) == (1 if command else 0)


# ── the wait ends with the write; without it nothing runs ──────────────────


class _HeldReply(FakeTransport):
    """The reply to message 10, a settings command, waits for the send limit."""

    def __init__(self) -> None:
        super().__init__()
        self.release = anyio.Event()

    async def send(self, *, channel_id, message, options=None):
        reply_to = options.reply_to if options is not None else None
        if reply_to is not None and reply_to.message_id == 10:
            await self.release.wait()
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


@pytest.mark.parametrize("slow", ["reply", "write"])
@pytest.mark.parametrize(
    "update",
    [
        _msg("hello", 11),
        _msg("/continue hello", 11),
        _msg("/queue hello", 11),
        replace(_msg("read this", 11), document=DOC),
        replace(_msg("", 11), document=DOC),
        replace(_msg("read this", 11), document=DOC, media_group_id="album"),
        replace(_msg("", 11), voice=TelegramVoice("v", None, None, None, {})),
    ],
    ids=["prompt", "continue", "queue", "upload", "bare upload", "album", "voice"],
)
async def test_1887_what_a_slow_settings_command_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_ctx: anyio.Event,
    update: TelegramIncomingMessage,
    slow: str,
) -> None:
    """In a busy chat only the command's reply was slow; its setting had long
    been saved. With the write itself outstanding, nothing is run or saved."""

    async def transcribe(**_: Any) -> str:
        return "hello"

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.3 if slow == "write" else 15.0)
    projects = {}
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
        projects[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
    runner, transport = ModeRecordingRunner(), _HeldReply()
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig(projects, "alpha"))
    cfg.bot = _UploadBot()
    cfg.session_mode = "chat"
    cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
    if slow == "reply":
        release_ctx.set()

    def saved(name: str) -> list[Path]:
        return list((tmp_path / name).rglob("hello*.txt"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/ctx set beta", 10)
        yield update
        if slow == "write":
            await anyio.sleep(0.8)
        elif update.document is not None:
            while not saved("beta"):
                await anyio.sleep(0.01)
        if slow == "reply" and (update.document is None or update.text):
            while not runner.directories:
                await anyio.sleep(0.01)
        release_ctx.set()
        transport.release.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    refused = [
        call["options"].reply_to.message_id
        for call in transport.send_calls
        if "this message wasn't handled" in call["message"].text
    ]
    assert not saved("alpha")
    if slow == "write":
        assert refused == [11]  # once, and on that message
        assert not runner.directories and not saved("beta")
    else:
        assert refused == []
        assert set(runner.directories.values()) <= {tmp_path / "beta"}


async def test_1887_a_command_that_changes_no_run_setting_holds_nothing_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    never = anyio.Event()

    async def held(*_: Any, **__: Any) -> None:
        await never.wait()

    monkeypatch.setattr(ChatPrefsStore, "set_followup_mode", held)
    runner = ModeRecordingRunner()
    cfg = _cfg(tmp_path, runner, FakeTransport())

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/steer", 10)
        yield _msg("hello", 11)
        while not runner.modes:
            await anyio.sleep(0.01)
        never.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(cfg, poller)
    assert runner.modes == [None]


# ── #1949: /<project> on its own, then /continue, in a forum topic ─────────


class TopicChat:
    """A forum topic on alpha; a message waits up to 30 s for more text, so only
    what a /continue sends on its way can have been handled."""

    def __init__(self, tmp_path: Path) -> None:
        self.runner, self.transport = ProjectRecordingRunner(), FakeTransport()
        projects = {}
        for name in ("alpha", "beta", "gamma"):
            (tmp_path / name).mkdir()
            projects[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
        self.cfg = _cfg(
            tmp_path,
            self.runner,
            self.transport,
            ProjectsConfig(projects, "alpha"),
        )
        self.cfg.forward_coalesce_s = 30.0
        self.cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")
        self.store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))

    async def send(self, *updates: TelegramIncomingMessage, runs: int = 1) -> None:
        await self.store.set_context(CHAT, 7, RunContext(project="alpha"))

        async def poller(_cfg: TelegramBridgeConfig):
            for update in updates:
                yield update
            while len(self.runner.ran) < runs:
                await anyio.sleep(0.01)
            await anyio.wait_all_tasks_blocked()

        with anyio.fail_after(10):
            await telegram_loop.run_main_loop(self.cfg, poller)

    async def bound(self, thread_id: int = 7) -> RunContext | None:
        return await self.store.get_context(CHAT, thread_id)

    @property
    def said(self) -> list[str]:
        return [call["message"].text for call in self.transport.send_calls]

    def dropped(self) -> list[str]:
        return [text for text in self.said if "Dropped" in text]


def _in_topic(text: str, message_id: int, **changes: Any) -> TelegramIncomingMessage:
    return replace(_msg(text, message_id), thread_id=7, **changes)


GROUP: dict[str, Any] = {"chat_type": "supergroup", "is_forum": True}


@pytest.mark.parametrize(
    ("before", "bound"),
    [
        (["/beta"], RunContext("beta")),
        (["/beta@untether_bot"], RunContext("beta")),
        (["/codex /beta"], RunContext("beta")),
        (["/beta", "/beta"], RunContext("beta")),
        (["/gamma", "/beta"], RunContext("beta")),
        (["/ctx set gamma", "/beta"], RunContext("beta")),
        (["/beta", "/ctx set gamma"], RunContext("gamma")),
        (["/gamma", "/beta", "/ctx"], RunContext("beta")),
    ],
)
async def test_1949_continue_runs_in_the_project_sent_just_before_it(
    tmp_path: Path, before: list[str], bound: RunContext
) -> None:
    chat = TopicChat(tmp_path)
    sent = [_in_topic(text, 10 + i) for i, text in enumerate(before)]
    await chat.send(*sent, _in_topic("/continue go", 20))
    assert chat.runner.ran == [("go", bound.project)]
    assert await chat.bound() == bound
    assert chat.dropped() == []


async def test_1949_a_branch_is_switched_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[RunContext | None] = []

    def run_cwd(_self: TransportRuntime, context: RunContext | None) -> Path:
        seen.append(context)
        return tmp_path / "beta"

    monkeypatch.setattr(TransportRuntime, "resolve_run_cwd", run_cwd)
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic("/beta @feat/x", 10), _in_topic("/continue go", 11))
    assert set(seen) == {RunContext("beta", "feat/x")}
    assert await chat.bound() == RunContext("beta", "feat/x")


@pytest.mark.parametrize(
    "sent", ["/beta", "/beta /codex do this", "/beta /codex|and that"]
)
async def test_1296_planmode_is_for_the_project_sent_just_before_it(
    tmp_path: Path, sent: str
) -> None:
    """What waits with it goes on its way too: /planmode drops nothing."""
    chat = TopicChat(tmp_path)
    beta = ProjectConfig(
        "beta", tmp_path / "beta", Path(".worktrees"), default_engine="claude"
    )
    chat.cfg.runtime._projects.projects["beta"] = beta
    updates = [_in_topic(text, 10 + i) for i, text in enumerate(sent.split("|"))]
    await chat.send(
        *updates,
        _in_topic("/planmode on", 20),
        _in_topic("/continue /alpha go", 21),
    )
    prefs = shared_prefs_store(tmp_path / "untether.toml")
    stored = await prefs.get_engine_override(CHAT, "claude")
    assert stored is not None and stored.permission_mode == "plan"
    assert chat.dropped() == []


async def test_1949_continue_without_a_prompt(tmp_path: Path) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic("/beta", 10), _in_topic("/continue", 11))
    ((_, folder),) = chat.runner.ran
    assert folder == "beta"


@pytest.mark.parametrize("window", [0.0, 0.05])
@pytest.mark.parametrize("then", ["/continue go", "go"])
@pytest.mark.parametrize("sent", ["/beta", "/beta do this"])
async def test_1949_a_switch_still_on_its_way(
    tmp_path: Path, window: float, then: str, sent: str
) -> None:
    """In a group the admin lookup takes a second or two: by then the switch is
    no longer waiting for more text. Nobody waits for the prompt's own run."""
    chat = TopicChat(tmp_path)
    chat.cfg.forward_coalesce_s = window
    expected = [("go", "beta")]
    if sent != "/beta":
        expected.insert(0, ("do this", "beta"))
    looking = anyio.Event()

    class SlowBot(FakeBot):
        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            if user_id == CHAT:  # not the bot itself, at the start
                looking.set()
                await anyio.sleep(0.3)
            return await super().get_chat_member(chat_id, user_id)

    chat.cfg.bot = SlowBot()
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic(sent, 10, **GROUP)
        if window:
            await looking.wait()
        yield _in_topic(then, 11, **GROUP)
        while len(chat.runner.ran) < len(expected):
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == expected


@pytest.mark.parametrize("renaming_already", [False, True])
async def test_1949_a_slow_rename_does_not_hold_the_continue(
    tmp_path: Path, renaming_already: bool
) -> None:
    chat = TopicChat(tmp_path)
    renaming = anyio.Event()

    class RenamingBot(FakeBot):
        async def edit_forum_topic(self, *_: Any, **__: Any) -> bool:
            renaming.set()
            while not chat.runner.ran:
                await anyio.sleep(0.01)
            return True

    chat.cfg.bot = RenamingBot()
    if renaming_already:
        chat.cfg.forward_coalesce_s = 0.0
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/beta", 10)
        if renaming_already:
            await renaming.wait()
        yield _in_topic("/continue go", 11)
        while not chat.runner.ran:
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == [("go", "beta")]


@pytest.mark.parametrize("window", [0.0, 0.2])
async def test_1949_a_switch_refused_as_the_continue_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: float
) -> None:
    """Refused, and gone, while the /continue looks up its own chat."""
    chat = TopicChat(tmp_path)
    chat.cfg.forward_coalesce_s = window
    looking, refuse = anyio.Event(), anyio.Event()

    class Bot(FakeBot):
        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            if user_id != CHAT:
                return await super().get_chat_member(chat_id, user_id)
            looking.set()
            await refuse.wait()
            return ChatMember(status="member")

    original = ChatPrefsStore.get_context
    arriving = [False]

    async def slow_get(self: ChatPrefsStore, chat_id: int) -> Any:
        if arriving[0] and not refuse.is_set():
            refuse.set()
            await anyio.sleep(0.4)
        return await original(self, chat_id)

    monkeypatch.setattr(ChatPrefsStore, "get_context", slow_get)
    chat.cfg.bot = Bot()
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/beta", 10, **GROUP)
        if not window:
            await looking.wait()
        arriving[0] = True
        yield _in_topic("/continue go", 11, **GROUP)
        await anyio.wait_all_tasks_blocked()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == []
    assert "/continue wasn't started" in chat.said[-1]


async def test_1949_a_continue_held_behind_a_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch has long been refused when its turn comes; one sent after the
    refusal runs."""
    chat = TopicChat(tmp_path)
    chat.cfg.forward_coalesce_s = 0.05

    class Bot(FakeBot):
        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            if user_id == CHAT:
                return ChatMember(status="member")
            return await super().get_chat_member(chat_id, user_id)

    async def transcribe(**_: Any) -> None:
        while not any("admins only" in text for text in chat.said):
            await anyio.sleep(0.01)
        await anyio.sleep(0.1)

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    chat.cfg.bot = Bot()
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))
    voice = TelegramVoice("v", None, None, None, {})

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/beta", 10, **GROUP)
        yield _in_topic("", 11, voice=voice, sender_id=5, **GROUP)
        yield _in_topic("/continue go", 12, **GROUP)
        while not any("/continue wasn't started" in text for text in chat.said):
            await anyio.sleep(0.01)
        yield _in_topic("/continue again", 13, **GROUP)
        while not chat.runner.ran:
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == [("again", "alpha")]


@pytest.mark.parametrize("why", ["disk full", "unreadable"])
async def test_1949_a_switch_that_is_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The /continue isn't run, the topic stays as it was and the bot goes on."""
    from untether.telegram import state_store

    chat = TopicChat(tmp_path)
    write, read = state_store.atomic_write_json, Path.read_bytes
    failing = [False]
    original = TopicStateStore.set_context

    async def set_context(self: TopicStateStore, *args: Any, **kwargs: Any) -> bool:
        if args[2].project != "beta":
            return await original(self, *args, **kwargs)
        self._mtime_ns = None  # read it again
        failing[0] = True
        try:
            return await original(self, *args, **kwargs)
        finally:
            failing[0] = False

    def broken_write(*args: Any, **kwargs: Any) -> None:
        if failing[0] and why == "disk full":
            raise OSError(28, "No space left on device")
        write(*args, **kwargs)

    def broken_read(path: Path) -> bytes:
        if failing[0] and why == "unreadable":
            raise OSError(5, "Input/output error")
        return read(path)

    monkeypatch.setattr(TopicStateStore, "set_context", set_context)
    monkeypatch.setattr(state_store, "atomic_write_json", broken_write)
    monkeypatch.setattr(Path, "read_bytes", broken_read)
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/beta", 10)
        yield _in_topic("/continue go", 11)
        while not any("/continue wasn't started" in text for text in chat.said):
            await anyio.sleep(0.01)
        yield _in_topic("/continue again", 12)
        while not chat.runner.ran:
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == [("again", "alpha")]
    assert any("couldn't be saved" in text for text in chat.said)


async def test_1949_a_refused_continue_is_nothing_that_waits(tmp_path: Path) -> None:
    """Its reply can wait long for Telegram; a /cancel sent meanwhile isn't for it."""
    chat = TopicChat(tmp_path)
    waiting: list[bool] = []
    real = chat.transport.send

    async def send(**kwargs: Any) -> Any:
        if "wasn't started" in kwargs["message"].text:
            waiting.append(
                bool(
                    arrival_order.drop_waiting(
                        CHAT, thread_filter=None, command="cancel", in_flight=True
                    )
                )
            )
        return await real(**kwargs)

    chat.transport.send = send  # type: ignore[method-assign]
    await chat.send(
        _in_topic("/beta /alpha", 10), _in_topic("/continue go", 11), runs=0
    )
    assert waiting == [False]


async def test_1949_a_slow_refusal_holds_nobody_else_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.5)
    chat = TopicChat(tmp_path)
    chat.transport = _HeldReply()  # nothing answers message 10

    class Bot(FakeBot):
        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            if user_id == 5:
                return ChatMember(status="member")
            return await super().get_chat_member(chat_id, user_id)

    chat.cfg.bot = Bot()
    chat.cfg.exec_cfg = replace(chat.cfg.exec_cfg, transport=chat.transport)
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/beta", 10, sender_id=5, **GROUP)
        yield _in_topic("/continue go", 11, **GROUP)
        while not chat.runner.ran:
            await anyio.sleep(0.01)
        chat.transport.release.set()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == [("go", "alpha")]


@pytest.mark.parametrize("command", ["/new", "/cancel"])
@pytest.mark.parametrize("sent", ["/beta", "/beta do this"])
async def test_1949_a_dropped_switch_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, sent: str
) -> None:
    """Dropped while it waits for the /ctx set before it."""
    chat = TopicChat(tmp_path)
    chat.cfg.forward_coalesce_s = 0.0
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))
    release = anyio.Event()
    original = TopicStateStore.set_context

    async def slow(self: TopicStateStore, *args: Any, **kwargs: Any) -> bool:
        if args[2].project == "gamma":
            await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TopicStateStore, "set_context", slow)

    async def poller(_cfg: TelegramBridgeConfig):
        yield _in_topic("/ctx set gamma", 10)
        yield _in_topic(sent, 11)
        await anyio.wait_all_tasks_blocked()
        yield _in_topic(command, 12)
        await anyio.wait_all_tasks_blocked()
        release.set()
        await anyio.wait_all_tasks_blocked()

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert await chat.bound() == RunContext("gamma")
    assert chat.runner.ran == []
    (notice,) = chat.dropped()
    assert f"Dropped 1 message sent just before {command}" in notice


async def test_1949_set_context_says_when_it_was_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    assert await store.set_context(CHAT, 7, RunContext(project="alpha")) is True
    read_bytes = Path.read_bytes

    def unreadable(path: Path) -> bytes:
        raise OSError(5, "Input/output error")

    other = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert await other.set_context(CHAT, 7, RunContext(project="beta")) is False
    assert await other.get_context(CHAT, 7) is None  # nor does a retry get it
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert await other.get_context(CHAT, 7) == RunContext(project="alpha")

    def full(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_save_locked", full)
    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with pytest.raises(OSError, match="No space"):
        await store.set_context(CHAT, 7, RunContext(project="beta"))
    assert await store.get_context(CHAT, 7) == RunContext(project="alpha")


@pytest.mark.parametrize("why", ["not_admin", "lookup_failed", "two projects", "slow"])
async def test_1949_continue_does_not_run_without_the_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    chat = TopicChat(tmp_path)

    class Bot(FakeBot):
        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            if user_id != CHAT:
                return await super().get_chat_member(chat_id, user_id)
            if why == "slow":
                await anyio.sleep(0.5)
            return ChatMember(status="member") if why == "not_admin" else None

    chat.cfg.bot = Bot()
    if why == "slow":
        monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    text = "/beta /gamma" if why == "two projects" else "/beta"
    await chat.send(
        _in_topic(text, 10, **GROUP), _in_topic("/continue go", 11, **GROUP), runs=0
    )
    assert chat.runner.ran == []
    assert await chat.bound() == RunContext("alpha")
    (refusal,) = [
        call["message"].text
        for call in chat.transport.send_calls
        if call["options"].reply_to is not None
        and call["options"].reply_to.message_id == 11
    ]
    if why == "slow":
        assert "wasn't handled" in refusal
    else:
        assert refusal == (
            "/continue wasn't started: the message you sent just before it didn't"
            " change this topic's project. Send /continue again to go on without it."
        )


async def test_1949_a_project_that_cannot_be_used_is_not_replaced_by_the_old_one(
    tmp_path: Path,
) -> None:
    """The topic is switched, and the run then can't start: no git repository."""
    chat = TopicChat(tmp_path)
    await chat.send(
        _in_topic("/beta @feat/x", 10), _in_topic("/continue go", 11), runs=0
    )
    assert await chat.bound() == RunContext("beta", "feat/x")
    assert chat.runner.ran == []
    assert any("Check the @branch" in text for text in chat.said), chat.said


@pytest.mark.parametrize(
    ("waiting", "count"),
    [
        ([_in_topic("/beta", 10), _in_topic("do this", 11)], 1),
        (
            [
                _in_topic("/beta", 10),
                _in_topic("look", 11, raw={"forward_date": 1}),
                _in_topic("here", 12, raw={"forward_date": 1}),
            ],
            2,
        ),
    ],
    ids=["text", "forwards"],
)
async def test_1949_what_waits_with_the_switch_is_dropped(
    tmp_path: Path, waiting: list[TelegramIncomingMessage], count: int
) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(*waiting, _in_topic("/continue go", 20))
    assert chat.runner.ran == [("go", "beta")]
    (notice,) = chat.dropped()
    assert f"Dropped {count} message" in notice


@pytest.mark.parametrize("text", ["/beta do this", "do this", "/codex"])
async def test_1949_continue_still_drops_a_prompt(tmp_path: Path, text: str) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic(text, 10), _in_topic("/continue go", 11))
    assert chat.runner.ran == [("go", "alpha")]
    assert await chat.bound() == RunContext("alpha")
    (notice,) = chat.dropped()
    assert "Dropped 1 message sent just before /continue" in notice


@pytest.mark.parametrize("command", ["/new", "/cancel"])
async def test_1949_new_and_cancel_drop_the_switch(
    tmp_path: Path, command: str
) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic("/beta", 10), _in_topic(command, 11), runs=0)
    assert await chat.bound() == RunContext("alpha")
    (notice,) = chat.dropped()
    assert f"Dropped 1 message sent just before {command}" in notice


async def test_1949_an_ordinary_chat_is_as_before(tmp_path: Path) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_msg("/beta", 10), _msg("/continue go", 11))
    assert chat.runner.ran == [("go", "alpha")]
    assert len(chat.dropped()) == 1


async def test_1949_another_member_s_switch_is_left_alone(tmp_path: Path) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic("/beta", 10, sender_id=5), _in_topic("/continue go", 11))
    assert chat.runner.ran == [("go", "alpha")]
    assert chat.dropped() == []


async def test_1949_a_switch_in_another_topic_is_left_alone(tmp_path: Path) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(
        replace(_msg("/beta", 10), thread_id=8), _in_topic("/continue go", 11)
    )
    assert chat.runner.ran == [("go", "alpha")]
    assert await chat.bound(8) is None  # it still waits for more text
    assert chat.dropped() == []


async def test_1949_ctx_shows_the_switch_sent_just_before_it(tmp_path: Path) -> None:
    chat = TopicChat(tmp_path)
    await chat.send(_in_topic("/beta", 10), _in_topic("/ctx", 11), runs=0)
    (shown,) = [text for text in chat.said if "bound ctx" in text]
    assert "beta" in shown and "alpha" not in shown


@pytest.mark.parametrize("last", ["alpha", "beta", "gamma", None])
async def test_1887_the_last_binding_names_the_topic(
    tmp_path: Path, last: str | None
) -> None:
    """From alpha to beta, and on to *last* while Telegram still renames it: a
    late rename neither undoes that nor has the last word."""
    from untether.telegram.topics import _maybe_rename_topic

    store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    shown = ["alpha"]  # the names Telegram has shown

    async def bind(project: str) -> None:
        context = RunContext(project=project)
        await store.set_context(CHAT, 7, context)
        await _maybe_rename_topic(
            cfg, store, chat_id=CHAT, thread_id=7, context=context
        )

    class Bot(FakeBot):
        async def edit_forum_topic(self, *_: Any, name: str, **__: Any) -> bool:
            if name == "beta" and len(shown) == 1:
                if last is None:
                    await store.clear_context(CHAT, 7)
                else:
                    await store.set_context(CHAT, 7, RunContext(project=last))
                    if last == "alpha":  # its own rename finds the name unchanged
                        await _maybe_rename_topic(
                            cfg,
                            store,
                            chat_id=CHAT,
                            thread_id=7,
                            context=RunContext(project=last),
                        )
            shown.append(name)
            return True

    projects = {
        name: ProjectConfig(name, tmp_path, Path(".worktrees"))
        for name in ("alpha", "beta", "gamma")
    }
    cfg = _cfg(
        tmp_path,
        ModeRecordingRunner(),
        FakeTransport(),
        ProjectsConfig(projects, "alpha"),
    )
    cfg.bot = Bot()
    await store.set_context(CHAT, 7, RunContext(project="alpha"), topic_title="alpha")
    await bind("beta")
    bound = await store.get_context(CHAT, 7)
    assert (bound.project if bound is not None else None) == last
    assert shown[-1] == (last or "beta")
    snapshot = await store.get_thread(CHAT, 7)
    assert snapshot is not None and snapshot.topic_title == shown[-1]


async def _voice_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *steps: Any,
    listen: str = "all",
) -> tuple[list[tuple[str, bool]], list[str], list[str]]:
    """A run is working on "long job"; then *steps*, one after the other. A
    voice note takes until the end to transcribe; a callable step gets what was
    stopped so far. (prompt, resumed) of each run, the prompts of the stopped
    ones and what the bot sent."""
    transport, release = FakeTransport(), anyio.Event()
    runs: list[tuple[str, bool]] = []
    stopped: list[str] = []
    working = anyio.Event()

    class Runner(MockRunner):
        async def run(self, prompt, resume):
            runs.append((prompt.splitlines()[-1], resume is not None))
            token = resume or ResumeToken(engine="codex", value=f"s{len(runs)}")
            yield StartedEvent(engine="codex", resume=token, title="t")
            if "long job" in prompt:
                working.set()
                try:
                    await anyio.sleep_forever()
                finally:
                    stopped.append("long job")
            yield CompletedEvent(engine="codex", ok=True, answer="ok", resume=token)

    async def transcribe(*, msg: Any, **_: Any) -> str:
        await release.wait()
        return f"spoken {msg.message_id}"

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    runner = Runner(events=[], engine="codex", answer="")
    cfg = _cfg(tmp_path, runner, transport, ProjectsConfig({"here": project}, "here"))
    cfg.session_mode = "chat"
    cfg.voice_show_transcription = False
    if listen == "mentions":
        prefs = ChatPrefsStore(tmp_path / "telegram_chat_prefs_state.json")
        await prefs.set_listen_mode(CHAT, "mentions")

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("/codex long job", 10)
        await working.wait()
        for step in steps:
            if callable(step):
                await anyio.sleep(0.1)
                step(stopped)
            else:
                yield step
        await anyio.sleep(0.1)
        release.set()

    with anyio.fail_after(10):
        await telegram_loop.run_main_loop(cfg, poller)
    return runs, stopped, [c["message"].text for c in transport.send_calls]


def _voice(message_id: int, **changes: Any) -> TelegramIncomingMessage:
    note = TelegramVoice(f"v{message_id}", None, None, None, {})
    return replace(_msg("", message_id), voice=note, **changes)


def _is_stopped(stopped: list[str]) -> None:
    assert stopped == ["long job"]


@pytest.mark.parametrize("command", ["/cancel", "/new"])
async def test_1894_the_work_stops_though_a_voice_note_is_being_transcribed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    runs, _, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11),
        _msg("and typed", 12),
        _msg(command, 13),
        _msg("the next one", 14),
        _is_stopped,  # with the transcription still running
        _msg("and another", 15),
    )
    assert [prompt for prompt, _ in runs[1:]] == ["the next one", "and another"]
    # /new has cleared the session before the next prompt.
    assert runs[1][1] is (command == "/cancel")
    notices = [text for text in sent if "Dropped" in text]
    assert len(notices) == 1
    assert f"Dropped 2 messages sent just before {command}" in notices[0]
    assert not any("nothing running" in text for text in sent)


@pytest.mark.parametrize("command", ["/cancel", "/new"])
@pytest.mark.parametrize(
    "behind", ["/fix-issue 123", "/at 60s later", "/codex now", "/continue go on"]
)
async def test_1894_whatever_starts_a_run_goes_with_the_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, behind: str
) -> None:
    from untether.telegram import at_scheduler

    runs, _, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11),
        _msg(behind, 12),
        _msg(command, 13),
        _is_stopped,
    )
    assert len(runs) == 1  # only the long job
    assert at_scheduler.cancel_pending_for_chat(CHAT) == 0
    assert not any("Scheduled" in text for text in sent)
    (notice,) = [text for text in sent if "Dropped" in text]
    assert f"Dropped 2 messages sent just before {command}" in notice


async def test_1894_another_persons_voice_note_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs, _, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11, sender_id=999, chat_type="supergroup"),
        replace(_msg("/cancel", 12), chat_type="supergroup"),
        _is_stopped,
    )
    assert any("spoken 11" in prompt for prompt, _ in runs)
    assert not any("Dropped" in text for text in sent)


async def test_1894_a_cancel_of_one_card_leaves_the_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs, stopped, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11),
        replace(_msg("/cancel", 12), reply_to_message_id=1),  # the run's card
        _is_stopped,
    )
    assert any("spoken 11" in prompt for prompt, _ in runs)
    assert not any("Dropped" in text for text in sent)


async def test_1894_a_setting_sent_before_the_cancel_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11),
        _msg("/verbose on", 12),
        _msg("/cancel", 13),
        _is_stopped,
    )
    assert any("Dropped 1 message" in text for text in sent)
    assert any("verbose" in text.lower() for text in sent)


async def test_1894_a_voice_note_not_meant_for_the_bot_is_not_mentioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = {"chat_type": "supergroup"}
    _, _, sent = await _voice_chat(
        tmp_path,
        monkeypatch,
        _voice(11, sender_id=999, **group),
        _voice(12, **group),
        replace(_msg("/cancel", 13), **group),
        _is_stopped,
        listen="mentions",
    )
    assert not any("Dropped" in text for text in sent)
