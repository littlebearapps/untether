"""#1960: an album is for the project and engine the chat had when it was sent."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeTransport
from tests.test_settings_barrier import (
    CHAT,
    DOC,
    ProjectRecordingRunner,
    _cfg,
    _msg,
    _part,
    _UploadBot,
)
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.model import ResumeToken
from untether.router import AutoRouter, RunnerEntry
from untether.settings import TelegramFilesSettings, TelegramTopicsSettings
from untether.telegram import settings_barrier
from untether.telegram.api_models import File
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramVoice

pytestmark = pytest.mark.anyio

VOICE = TelegramVoice("v", None, None, None, {})


class _Bot(_UploadBot):
    """The download takes a while."""

    async def get_file(self, file_id: str) -> File | None:
        return File(file_path=f"files/{file_id}")

    async def download_file(self, file_path: str) -> bytes | None:
        await anyio.sleep(0.1)
        return b"hello"


class _Runner(ProjectRecordingRunner):
    def __init__(self, engine: str, engines: list[str]) -> None:
        super().__init__()
        self.engine, self.engines = engine, engines

    async def run(self, prompt: str, resume: ResumeToken | None):
        self.engines.append(self.engine)
        async for event in super().run(prompt, resume):
            yield event


async def _send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *updates: Any,
    start: str = "alpha",
    topic: bool = False,
    save_s: float = 0.0,
    default: str | None = "alpha",
) -> tuple[list[str], list[str]]:
    """Feed *updates* (a number: wait so long) with a 0.2 s album window: the
    projects that got files, and the engines that ran. A voice note takes 0.3 s
    and a ``/ctx`` *save_s* to save."""
    projects, engines = {}, []
    for name in ("alpha", "beta", "gamma"):
        (tmp_path / name).mkdir()
        projects[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
    runners = [_Runner(name, engines) for name in ("codex", "claude")]
    cfg = _cfg(tmp_path, runners[0], FakeTransport(), ProjectsConfig(projects, default))
    cfg.runtime._router = AutoRouter(
        entries=[RunnerEntry(engine=r.engine, runner=r) for r in runners],
        default_engine="codex",
    )
    cfg.bot = _Bot()
    cfg.media_group_debounce_s = 0.2
    cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
    if topic:
        cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")
        store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
        await store.set_context(CHAT, 7, RunContext(project=start))
        updates = tuple(
            u if isinstance(u, float) else replace(u, thread_id=7) for u in updates
        )
    else:
        prefs = shared_prefs_store(tmp_path / "untether.toml")
        await prefs.set_context(CHAT, RunContext(project=start))

    for owner in (ChatPrefsStore, TopicStateStore):

        def slowly(original: Any) -> Any:
            async def set_context(self: Any, *args: Any, **kwargs: Any) -> Any:
                await anyio.sleep(save_s)
                return await original(self, *args, **kwargs)

            return set_context

        monkeypatch.setattr(owner, "set_context", slowly(owner.set_context))

    async def transcribe(**_: Any) -> None:
        await anyio.sleep(0.3)

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)

    async def poller(_cfg: Any):
        await anyio.wait_all_tasks_blocked()
        idle = len(anyio.get_running_tasks())
        for update in updates:
            if isinstance(update, float):
                await anyio.sleep(update)
            else:
                yield update
        await anyio.sleep(0.05)
        while len(anyio.get_running_tasks()) > idle:  # albums, saves and runs
            await anyio.sleep(0.02)

    with anyio.fail_after(30):
        await telegram_loop.run_main_loop(cfg, poller)
    saved = {path.relative_to(tmp_path).parts[0] for path in tmp_path.rglob("*.txt")}
    folders = {folder for runner in runners for _, folder in runner.ran}
    assert folders <= saved
    return sorted(saved), engines


@pytest.mark.parametrize("topic", [False, True])
@pytest.mark.parametrize("caption", ["read this", "", "/file put docs/"])
@pytest.mark.parametrize(
    ("switch", "ahead"),
    [("/ctx set gamma", ""), ("/ctx set gamma", "voice"), ("/ctx clear", "")],
)
async def test_1960_an_album_stays_in_the_project_it_was_sent_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    caption: str,
    ahead: str,
    topic: bool,
) -> None:
    voice = [replace(_msg("", 10), voice=VOICE)] if ahead else []
    saved, engines = await _send(
        tmp_path,
        monkeypatch,
        *voice,
        _part("a", 11, caption),
        _part("a", 12),
        _msg(switch, 13),
        start="beta",
        topic=topic,
    )
    assert saved == ["beta"]
    assert len(engines) == (caption == "read this")


@pytest.mark.parametrize("ahead", ["", "voice"])
@pytest.mark.parametrize("group", ["a", None])
@pytest.mark.parametrize("topic", [False, True])
async def test_1960_an_upload_stays_with_its_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ahead: str,
    group: str | None,
    topic: bool,
) -> None:
    voice = [replace(_msg("", 10), voice=VOICE)] if ahead else []
    _, engines = await _send(
        tmp_path,
        monkeypatch,
        *voice,
        replace(_msg("read this", 11), document=DOC, media_group_id=group),
        _msg("/agent set claude", 12),
        topic=topic,
    )
    assert engines == ["codex"]


@pytest.mark.parametrize("before", [[_msg("/agent set claude", 10)], []])
async def test_1960_the_captions_and_the_chats_engine_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: list[Any]
) -> None:
    _, engines = await _send(
        tmp_path,
        monkeypatch,
        *before,
        _part("a", 11, "read this" if before else "/claude read this"),
        _msg("/agent set codex", 12),
    )
    assert engines == ["claude"]


@pytest.mark.parametrize("topic", [False, True])
@pytest.mark.parametrize("caption", ["read this", "", "/file put docs/"])
@pytest.mark.parametrize("save_s", [0.0, 0.05, 0.5])
async def test_1960_the_switch_before_the_album_counts_and_the_one_after_does_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    save_s: float,
    caption: str,
    topic: bool,
) -> None:
    """Also when the first is still being saved (#1804)."""
    saved, _ = await _send(
        tmp_path,
        monkeypatch,
        _msg("/ctx set beta", 10),
        _part("a", 11, caption),
        _part("a", 12),
        _msg("/ctx set gamma", 13),
        save_s=save_s,
        topic=topic,
    )
    assert saved == ["beta"]


async def test_1960_a_chat_with_only_its_own_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#562: neither a topic nor a default project."""
    saved, _ = await _send(
        tmp_path, monkeypatch, _part("a", 11), start="beta", default=None
    )
    assert saved == ["beta"]


@pytest.mark.parametrize("group", ["a", None])
async def test_1960_the_engine_set_after_an_upload_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str | None
) -> None:
    _, engines = await _send(
        tmp_path,
        monkeypatch,
        _msg("/ctx set beta", 10),
        replace(_msg("read this", 11), document=DOC, media_group_id=group),
        _msg("/agent set claude", 12),
        save_s=0.1,
    )
    assert engines == ["codex"]


@pytest.mark.parametrize("why", ["too late", "unreadable", "not read", "read later"])
async def test_1960_settings_that_cannot_be_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """What the chat has once its window is over isn't what it was sent in."""
    said: list[str] = []
    real = FakeTransport.send

    async def send(self: Any, **kwargs: Any) -> Any:
        said.append(kwargs["message"].text)
        return await real(self, **kwargs)

    monkeypatch.setattr(FakeTransport, "send", send)
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    if why == "unreadable":

        async def broken(*_: Any) -> None:
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(ChatPrefsStore, "get_default_engine", broken)
    if why == "not read":  # the store answers from memory then

        async def from_memory(self: Any, *_: Any) -> None:
            self._loaded = False

        monkeypatch.setattr(ChatPrefsStore, "get_default_engine", from_memory)
    if why == "read later":  # only the project came from memory
        project = ChatPrefsStore.get_context

        async def not_read(self: Any, *args: Any) -> Any:
            found = await project(self, *args)
            self._loaded = False
            return found

        monkeypatch.setattr(ChatPrefsStore, "get_context", not_read)
    saved, engines = await _send(
        tmp_path,
        monkeypatch,
        _msg("/ctx set beta", 10),
        _part("a", 11),
        _part("a", 12, "/file put docs/"),
        save_s=0.15 if why == "too late" else 0.0,
    )
    assert (saved, engines) == ([], [])
    assert len([text for text in said if "this message wasn't handled" in text]) == 1


@pytest.mark.parametrize("parts", [2, 5])
async def test_1960_an_album_waits_one_window_after_its_last_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parts: int
) -> None:
    """The look at the settings lets the window start before the second part."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await anyio.sleep(seconds)

    class Buffer(telegram_loop.MediaGroupBuffer):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs | {"sleep": sleep})

    monkeypatch.setattr(telegram_loop, "MediaGroupBuffer", Buffer)
    saved, _ = await _send(
        tmp_path, monkeypatch, *(_part("a", 11 + part) for part in range(parts))
    )
    assert saved == ["alpha"]
    assert 0.1 < sum(waits) < 0.3  # it's 0.2 here; it was that twice
