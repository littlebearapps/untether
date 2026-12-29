"""#1914: ``/cancel`` and ``/new`` stop a file or album that is still being
downloaded: nothing saved, nothing run, and the notice counts it."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport
from tests.test_settings_barrier import CHAT, _cfg, _msg, _part, _voice
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.model import CompletedEvent, ResumeToken, StartedEvent
from untether.runners.mock import MockRunner
from untether.settings import TelegramFilesSettings, TelegramTopicsSettings
from untether.telegram.api_models import File
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.commands.file_transfer import (
    _discard_saved,
    _save_document_payload,
)
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramDocument, TelegramIncomingMessage

pytestmark = pytest.mark.anyio

GROUP = {"chat_type": "supergroup"}


class SlowBot(FakeBot):
    """A file whose name says "slow" is downloaded only once released."""

    def __init__(self) -> None:
        super().__init__()
        self.downloading = anyio.Event()
        self.release = anyio.Event()

    async def get_file(self, file_id: str) -> File:
        return File(file_path=f"files/{file_id}")

    async def download_file(self, file_path: str) -> bytes:
        if "slow" in file_path:
            self.downloading.set()
            await self.release.wait()
        return file_path.encode()

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        from untether.telegram.api_models import ChatMember

        return ChatMember(status="administrator")


def _file(
    message_id: int, caption: str = "", *, name: str = "slow.txt", **kw: Any
) -> TelegramIncomingMessage:
    doc = TelegramDocument(name, name, "text/plain", 5, {})
    return replace(_msg(caption, message_id), document=doc, **kw)


def _album(caption: str = "", **kw: Any) -> list[TelegramIncomingMessage]:
    """The first part is saved, the second still on its way."""
    return [
        replace(part, **kw)
        for part in (_part("quick", 11, caption), _part("slow", 12))
        for part in (replace(part, media_group_id="album"),)
    ]


async def _drive(
    tmp_path: Path,
    before: list[TelegramIncomingMessage],
    after: list[Any],
    *,
    engine: str = "claude",
    topics: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """*before*, and *after* once a file is being downloaded; then let it
    finish. The files saved, the prompts run and what the bot sent."""
    transport, bot = FakeTransport(), SlowBot()
    prompts: list[str] = []

    class Runner(MockRunner):
        async def run(self, prompt, resume):
            prompts.append(prompt.rsplit("\n\n[", 1)[0].splitlines()[-1])
            token = resume or ResumeToken(engine=engine, value="s1")
            yield StartedEvent(engine=engine, resume=token, title="t")
            yield CompletedEvent(engine=engine, resume=token, ok=True, answer="ok")

    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(
        tmp_path,
        Runner(engine=engine),
        transport,
        ProjectsConfig({"here": project}, "here"),
    )
    cfg.bot = bot
    cfg.session_mode = "chat"
    cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
    if topics:
        cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")
        store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
        for thread in (7, 8):
            await store.set_context(CHAT, thread, RunContext(project="here"))

    async def poller(_cfg: TelegramBridgeConfig):
        for update in before:
            yield update
        await bot.downloading.wait()
        for update in after:
            if isinstance(update, str):  # wait until the bot has said this
                while not any(
                    update in c["message"].text for c in transport.send_calls
                ):
                    await anyio.sleep(0.005)
            else:
                yield update
        await anyio.sleep(0.05)
        bot.release.set()
        await anyio.sleep(0.2)

    with anyio.fail_after(10):
        await telegram_loop.run_main_loop(cfg, poller)
    saved = sorted(path.name for path in tmp_path.rglob("*.txt"))
    return saved, prompts, [c["message"].text for c in transport.send_calls]


def _notice(sent: list[str]) -> str:
    (notice,) = [text for text in sent if "Dropped" in text]
    assert not any("nothing running" in text for text in sent)
    return notice


@pytest.mark.parametrize("command", ["/cancel", "/new"])
@pytest.mark.parametrize("caption", ["read this", "", "/file put kept.txt"])
@pytest.mark.parametrize("album", [False, True], ids=["file", "album"])
async def test_1914_a_stop_during_the_download(
    tmp_path: Path, command: str, caption: str, album: bool
) -> None:
    if album:
        caption = caption.replace("kept.txt", "kept/")
    saved, prompts, sent = await _drive(
        tmp_path,
        _album(caption) if album else [_file(11, caption)],
        [_msg(command, 13), _msg("the next one", 14)],
    )
    assert saved == []
    assert prompts == ["the next one"]
    assert f"Dropped 1 message sent just before {command}" in _notice(sent)


@pytest.mark.parametrize("engine", ["antigravity", "codex", "opencode", "pi"])
async def test_1914_on_every_engine(tmp_path: Path, engine: str) -> None:
    saved, prompts, sent = await _drive(
        tmp_path, [_file(11, "read this")], [_msg("/cancel", 12)], engine=engine
    )
    assert saved == [] and prompts == []
    assert "Dropped 1 message" in _notice(sent)


async def test_1914_an_album_and_a_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue's comment: the notice named only the voice note, and the
    album still ran."""
    monkeypatch.setattr(
        telegram_loop, "transcribe_voice", lambda **_: anyio.sleep_forever()
    )
    saved, prompts, sent = await _drive(
        tmp_path, _album("read this"), [_voice(13), _msg("/cancel", 14)]
    )
    assert saved == [] and prompts == []
    assert "Dropped 2 messages sent just before /cancel" in _notice(sent)


@pytest.mark.parametrize("caption", ["read this", "/file put kept.txt"])
async def test_1914_an_upload_behind_a_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caption: str
) -> None:
    monkeypatch.setattr(
        telegram_loop, "transcribe_voice", lambda **_: anyio.sleep_forever()
    )
    saved, prompts, sent = await _drive(
        tmp_path,
        [_file(10), _voice(11), _file(12, caption, name="behind.txt")],
        [_msg("/cancel", 13)],
    )
    assert saved == [] and prompts == []
    assert "Dropped 3 messages" in _notice(sent)


@pytest.mark.parametrize("command", ["/cancel", "/new"])
@pytest.mark.parametrize("album", [False, True], ids=["file", "album"])
@pytest.mark.parametrize("where", ["person", "topic", "reply"])
async def test_1914_what_stays(
    tmp_path: Path, command: str, album: bool, where: str
) -> None:
    """Another person's upload, one in another topic, and any upload when the
    stop is for one card."""
    if where == "reply" and command == "/new":
        pytest.skip("/new is never about one card")
    kw: dict[str, Any] = dict(GROUP)
    stop = replace(_msg(command, 13), **GROUP)
    if where == "person":
        kw["sender_id"] = 999
    elif where == "topic":
        forum = {"is_forum": True, "is_topic_message": True}
        kw |= {**forum, "thread_id": 7}
        stop = replace(stop, **forum, thread_id=8)
    else:
        stop = replace(stop, reply_to_message_id=1)
    upload = _album("read this", **kw) if album else [_file(11, "read this", **kw)]
    saved, prompts, sent = await _drive(
        tmp_path, upload, [stop], topics=where == "topic"
    )
    assert len(saved) == (2 if album else 1)
    assert prompts == ["read this"]
    assert not any("Dropped" in text for text in sent)


async def test_1914_a_replaced_file_is_not_deleted(tmp_path: Path) -> None:
    """``--force`` had replaced it before the stop: the old one is gone, so
    deleting the new one would leave nothing."""
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "quick11.txt").write_text("old")
    saved, _, sent = await _drive(
        tmp_path, _album("/file put --force kept/"), [_msg("/cancel", 13)]
    )
    assert saved == ["quick11.txt"]
    assert "Dropped 1 message" in _notice(sent)


async def test_1914_a_saved_file_is_not_called_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop while "saved …" is on its way to the chat."""
    sending, sent_it = anyio.Event(), anyio.Event()
    send = FakeTransport.send

    async def slow_send(self, *, channel_id, message, options=None):
        if message.text.startswith("saved"):
            sending.set()
            await sent_it.wait()
        return await send(self, channel_id=channel_id, message=message, options=options)

    monkeypatch.setattr(FakeTransport, "send", slow_send)
    transport = FakeTransport()
    project = ProjectConfig("here", tmp_path, Path(".worktrees"))
    cfg = _cfg(
        tmp_path,
        MockRunner(engine="claude"),
        transport,
        ProjectsConfig({"here": project}, "here"),
    )
    cfg.bot = SlowBot()
    cfg.files = TelegramFilesSettings(enabled=True)

    async def poller(_cfg: TelegramBridgeConfig):
        yield _file(11, "/file put quick.txt", name="quick.txt")
        await sending.wait()
        yield _msg("/cancel", 12)
        await anyio.sleep(0.05)
        sent_it.set()

    with anyio.fail_after(10):
        await telegram_loop.run_main_loop(cfg, poller)
    texts = [c["message"].text for c in transport.send_calls]
    assert (tmp_path / "quick.txt").exists()
    assert any(text.startswith("saved") for text in texts)
    assert not any("Dropped" in text for text in texts)


async def test_1914_late_parts_go_with_a_dropped_album(tmp_path: Path) -> None:
    saved, prompts, sent = await _drive(
        tmp_path,
        _album("read this"),
        [_msg("/cancel", 13), replace(_part("late", 14), media_group_id="album")],
    )
    assert saved == [] and prompts == []
    assert "Dropped 1 message" in _notice(sent)


@pytest.mark.parametrize("caption", ["/file put --force kept/", "/file put kept/"])
async def test_1914_a_file_another_upload_uses_too_stays(
    tmp_path: Path, caption: str
) -> None:
    """Saved again (or found identical) by someone else in the meantime."""
    first, slow = _album("/file put kept/")
    other = replace(first, message_id=20, text=caption, media_group_id="other")
    saved, _, sent = await _drive(
        tmp_path,
        [replace(first, **GROUP), replace(slow, **GROUP)],
        [
            replace(other, sender_id=999, **GROUP),
            "saved quick11.txt",
            replace(_msg("/cancel", 21), **GROUP),
        ],
    )
    assert saved == ["quick11.txt"]
    assert "Dropped 1 message" in _notice(sent)


async def test_1914_a_file_that_was_changed_since_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By an agent or an editor, while the album's next part was downloaded."""
    download = SlowBot.download_file

    async def edit_first(self, file_path: str) -> bytes:
        for path in tmp_path.rglob("quick11.txt"):
            path.write_text("edited")
        return await download(self, file_path)

    monkeypatch.setattr(SlowBot, "download_file", edit_first)
    saved, _, _ = await _drive(
        tmp_path, _album("/file put kept/"), [_msg("/cancel", 13)]
    )
    assert saved == ["quick11.txt"]


async def test_1914_the_same_file_twice_in_a_dropped_album(tmp_path: Path) -> None:
    first, slow = _album("read this")
    saved, prompts, _ = await _drive(
        tmp_path,
        [first, replace(first, message_id=10, text=""), slow],
        [_msg("/cancel", 13)],
    )
    assert saved == [] and prompts == []


@pytest.mark.parametrize("shared", [True, False])
async def test_1914_a_duplicate_does_not_hide_another_uploads_use(
    tmp_path: Path, shared: bool
) -> None:
    """The album finds its own file again after someone else's upload used it."""
    cfg = _cfg(tmp_path, MockRunner(engine="claude"), FakeTransport())
    cfg.bot = SlowBot()
    cfg.files = TelegramFilesSettings(enabled=True)
    upload = partial(
        _save_document_payload,
        cfg,
        document=TelegramDocument("quick", "quick.txt", "text/plain", 5, {}),
        run_root=tmp_path,
        rel_path=None,
        base_dir=Path("kept"),
        force=False,
    )
    album = [await upload()]
    if shared:
        assert (await upload()).reused
    album.append(await upload())
    assert album[1].reused
    _discard_saved(album)
    assert (tmp_path / "kept" / "quick.txt").exists() is shared
