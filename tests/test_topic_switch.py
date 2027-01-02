"""#1959: what is sent right behind ``/<project>`` in a forum topic is for that
project, or isn't handled at all."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot
from tests.test_settings_barrier import (
    CHAT,
    DOC,
    GROUP,
    ProjectRecordingRunner,
    TopicChat,
    _HeldReply,
    _in_topic,
    _msg,
)
from untether.config import ProjectConfig
from untether.context import RunContext
from untether.router import AutoRouter, RunnerEntry
from untether.settings import TelegramFilesSettings
from untether.telegram import settings_barrier
from untether.telegram.api_models import ChatMember, File
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.topic_state import TopicStateStore
from untether.telegram.types import TelegramVoice

pytestmark = pytest.mark.anyio

NOT_SWITCHED = "didn't change this topic's project"


class _Bot(FakeBot):
    """The sender is an admin or not, which takes *lookup_s* to find out."""

    def __init__(self, status: str = "administrator", lookup_s: float = 0.0) -> None:
        super().__init__()
        self.status, self.lookup_s = status, lookup_s

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        if user_id != CHAT:
            return await super().get_chat_member(chat_id, user_id)
        await anyio.sleep(self.lookup_s)
        return ChatMember(status=self.status)

    async def get_file(self, file_id: str) -> File | None:
        return File(file_path=f"files/{file_id}")

    async def download_file(self, file_path: str) -> bytes | None:
        return b"hello"


class Topic(TopicChat):
    """Claude is beta's engine, codex alpha's; each has a file of its own."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path)
        self.bot = self.cfg.bot = _Bot()
        self.cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
        self.path = tmp_path
        beta = ProjectConfig(
            "beta", tmp_path / "beta", Path(".worktrees"), default_engine="claude"
        )
        self.cfg.runtime._projects.projects["beta"] = beta
        claude = ProjectRecordingRunner()
        claude.engine, claude.ran = "claude", self.runner.ran
        self.cfg.runtime._router = AutoRouter(
            entries=[
                RunnerEntry(engine=r.engine, runner=r) for r in (self.runner, claude)
            ],
            default_engine="codex",
        )
        for name in ("alpha", "beta"):
            (tmp_path / name / "same.txt").write_text(f"from {name}")
            (tmp_path / name / f"only-{name}.txt").write_text("x")
        self.scheduled: list[str] = []

        def schedule(*args: Any, context: RunContext, **_: Any) -> str:
            self.scheduled.append(f"{args[3]} in {context.project}")
            return "at_1"

        async def transcribe(**_: Any) -> str:
            await anyio.sleep(0.05)
            return "go"

        from untether.telegram.commands import at

        monkeypatch.setattr(at, "schedule_delayed_run", schedule)
        monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)

    async def updates(self, *updates: Any, settle_s: float = 0.0) -> None:
        await self.store.set_context(CHAT, 7, RunContext(project="alpha"))

        async def poller(_cfg: Any):
            for update in updates:
                yield update
            for _ in range(3):
                await anyio.sleep(settle_s)
                await anyio.wait_all_tasks_blocked()

        with anyio.fail_after(10):
            await telegram_loop.run_main_loop(self.cfg, poller)

    async def outcome(self) -> str:
        """Which project it was for; "" when it was nothing."""
        prefs = shared_prefs_store(self.path / "untether.toml")
        # What /model or /reasoning wrote to: each project has its own engine.
        engines = {"claude": "beta", "codex": "alpha"}
        found = [folder for text, folder in self.runner.ran if "do this" not in text]
        found += [text.rsplit(" ", 1)[1] for text in self.scheduled]
        found += [
            call["content"].decode().split()[-1] for call in self.bot.document_calls
        ]
        for call in self.transport.send_calls:
            message = call["message"]
            found += [p for p in ("alpha", "beta") if f"only-{p}.txt" in str(message)]
            found += [p for e, p in engines.items() if f"engine: {e} (" in message.text]
        for name in ("alpha", "beta"):
            found += [name for _ in (self.path / name).glob("incoming/*")]
        for engine, name in engines.items():
            topic = await self.store.get_engine_override(CHAT, 7, engine)
            if topic is not None or await prefs.get_engine_override(CHAT, engine):
                found.append(name)
        (one,) = set(found) or {""}
        return one


VOICE = TelegramVoice("v", None, None, None, {})
PROMPTS: dict[str, dict[str, Any]] = {
    "queue": {"text": "/queue go"},
    "steer": {"text": "/steer go"},
    "engine": {"text": "/codex go"},
    "skill": {"text": "/some-skill go"},
    "voice": {"text": "", "voice": VOICE},
    "reply": {"text": "go", "reply_to_message_id": 3, "reply_to_text": "hi"},
}
COMMANDS: dict[str, dict[str, Any]] = {
    "at": {"text": "/at 60s go"},
    "file get": {"text": "/file get same.txt"},
    "browse": {"text": "/browse"},
    "agent": {"text": "/agent"},
    "model": {"text": "/model set some-model"},
    "reasoning": {"text": "/reasoning set high"},
    "planmode": {"text": "/planmode on"},
    "file put": {"text": "/file put incoming/", "document": DOC},
    "bare upload": {"text": "", "document": DOC},
    "bare album": {"text": "", "document": DOC, "media_group_id": "a"},
}
UPLOADS: dict[str, dict[str, Any]] = {
    "upload": {"text": "read this", "document": DOC},
    "album": {"text": "read this", "document": DOC, "media_group_id": "a"},
    # #2000: its caption isn't run as a command, so nothing ahead is dropped.
    **{
        f"album {text}": {"text": text, "document": DOC, "media_group_id": "a"}
        for text in ("/new", "/continue", "/cancel")
    },
}
ALL = PROMPTS | COMMANDS | UPLOADS


def _then(name: str, **changes: Any) -> Any:
    fields = {**ALL[name], **changes}
    return _in_topic(fields.pop("text"), 20, **fields)


@pytest.mark.parametrize("before", ["/beta", "/beta do this"])
@pytest.mark.parametrize("name", ALL)
async def test_1959_it_is_for_the_project_sent_just_before_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    before: str,
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    chat.bot.lookup_s = 0.05
    # A prompt that waits for more text itself is sent on its way by /ping.
    await chat.updates(
        _in_topic(before, 10, **GROUP),
        _then(name, **GROUP),
        _in_topic("/ping", 30, **GROUP),
        settle_s=0.1,
    )
    assert await chat.outcome() == "beta"
    assert await chat.bound() == RunContext("beta")
    assert [p for p in chat.runner.ran if "do this" in p[0]] == (
        [("do this", "beta")] if "do this" in before else []
    )
    assert len(chat.runner.ran) == ("do this" in before) + (name not in COMMANDS)
    assert chat.dropped() == []


async def test_2000_an_albums_caption_drops_no_text_sent_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    await chat.updates(
        _in_topic("/beta", 10, **GROUP),
        _in_topic("do this", 11, **GROUP),
        _then("album /continue", **GROUP),
        settle_s=0.1,
    )
    assert ("do this", "beta") in chat.runner.ran and chat.dropped() == []


@pytest.mark.parametrize("name", COMMANDS)
async def test_1959_a_ctx_set_still_being_saved_counts_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    original = TopicStateStore.set_context

    async def slow(self: TopicStateStore, *args: Any, **kwargs: Any) -> bool:
        if args[2].project == "beta":
            await anyio.sleep(0.1)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TopicStateStore, "set_context", slow)
    await chat.updates(_in_topic("/ctx set beta", 10), _then(name), settle_s=0.1)
    assert await chat.outcome() == "beta"


@pytest.mark.parametrize(
    ("name", "why"),
    [
        *((name, "not admin") for name in ALL),
        ("queue", "two projects"),
        ("file get", "two projects"),
    ],
)
async def test_1959_nothing_is_done_when_the_topic_was_not_switched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, why: str
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    # /file and the settings are for admins only themselves.
    chat.cfg.files = TelegramFilesSettings(
        enabled=True, auto_put_mode="prompt", allowed_user_ids=[CHAT]
    )
    if why == "not admin":
        chat.bot.status = "member"
    first = "/beta" if why == "not admin" else "/beta /gamma"
    await chat.updates(
        _in_topic(first, 10, **GROUP),
        _then(name, **GROUP),
        _in_topic("/ping", 30, **GROUP),
        settle_s=0.1,
    )
    assert await chat.outcome() == ""
    assert len([text for text in chat.said if NOT_SWITCHED in text]) == 1, chat.said


@pytest.mark.parametrize(
    "fields", [{}, {"document": DOC}, {"document": DOC, "media_group_id": "a"}]
)
async def test_1959_a_message_with_a_project_of_its_own_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    await chat.updates(
        _in_topic("/beta /gamma", 10),
        _in_topic("/gamma go", 11, **fields),
        _in_topic("/ping", 12),
        settle_s=0.1,
    )
    assert [folder for _, folder in chat.runner.ran] == ["gamma"]


@pytest.mark.parametrize("text", ["/gamma go", "/file put incoming/"])
@pytest.mark.parametrize("group", ["a", None])
async def test_1959_a_caption_that_decides_nothing_is_no_way_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, group: str | None
) -> None:
    """Without prompt mode a caption's project isn't looked at."""
    chat = Topic(tmp_path, monkeypatch)
    chat.cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="upload")
    await chat.updates(
        _in_topic("/beta /gamma", 10),
        _in_topic(text, 11, document=DOC, media_group_id=group),
        settle_s=0.1,
    )
    assert not list(tmp_path.rglob("hello*.txt"))
    assert len([text for text in chat.said if NOT_SWITCHED in text]) == 1


async def test_1959_a_topic_already_on_that_project_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an admin switches a topic, but here nothing had to be switched."""
    chat = Topic(tmp_path, monkeypatch)
    chat.bot.status = "member"
    await chat.updates(
        _in_topic("/alpha do this", 10, **GROUP),
        _in_topic("/queue go", 11, **GROUP),
        _in_topic("/ping", 12, **GROUP),
        settle_s=0.1,
    )
    assert chat.runner.ran == [("do this", "alpha"), ("go", "alpha")]
    assert not any(NOT_SWITCHED in text for text in chat.said)


async def test_1959_text_right_behind_it_still_joins_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    await chat.updates(
        _in_topic("/beta", 10),
        _in_topic("go", 11),
        _in_topic("/ping", 12),
        settle_s=0.1,
    )
    assert chat.runner.ran == [("go", "beta")]


async def test_1959_a_prompt_whose_switch_landed_as_it_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch's window ends while the text is looked at: too late to join it."""
    chat = Topic(tmp_path, monkeypatch)
    reads: list[int] = []
    original = ChatPrefsStore.get_context

    async def slow_get(self: ChatPrefsStore, chat_id: Any) -> Any:
        found = await original(self, chat_id)
        reads.append(1)
        if len(reads) == 2:  # the text's own
            await anyio.sleep(0.4)
        return found

    chat.cfg.forward_coalesce_s = 0.2
    monkeypatch.setattr(ChatPrefsStore, "get_context", slow_get)
    await chat.updates(_in_topic("/beta", 10), _in_topic("go", 11), settle_s=0.3)
    assert chat.runner.ran == [("go", "beta")]


@pytest.mark.parametrize("command", ["/ping", "/export"])
async def test_1959_commands_that_need_no_project_do_not_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    held = anyio.Event()

    async def held_lookup(chat_id: int, user_id: int) -> Any:
        if user_id == CHAT:
            await held.wait()
        return ChatMember(status="administrator")

    monkeypatch.setattr(chat.bot, "get_chat_member", held_lookup)
    dispatched: list[str] = []
    real = telegram_loop.dispatch_command

    async def dispatch(*args: Any, **kwargs: Any) -> None:
        dispatched.append(args[3])
        await real(*args, **kwargs)

    monkeypatch.setattr(telegram_loop, "dispatch_command", dispatch)
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: Any):
        yield _in_topic("/beta", 10, **GROUP)
        yield _in_topic(command, 11, **GROUP)
        while not dispatched:
            await anyio.sleep(0.01)
        held.set()

    with anyio.fail_after(3):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert dispatched == [command.split()[0][1:]]
    assert not any(NOT_SWITCHED in text for text in chat.said)


async def test_1959_an_ordinary_chat_waits_for_its_ctx_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    original = ChatPrefsStore.set_context

    async def slow(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await anyio.sleep(0.1)
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_context", slow)
    await chat.updates(
        _msg("/ctx set beta", 10), _msg("/file get same.txt", 11), settle_s=0.1
    )
    assert [call["content"] for call in chat.bot.document_calls] == [b"from beta"]


@pytest.mark.parametrize("command", ["/at 60s go", "/file get same.txt", "/browse"])
async def test_1959_a_refusal_that_waits_for_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The switch is refused, but its sender can't know yet."""
    chat = Topic(tmp_path, monkeypatch)
    chat.cfg.forward_coalesce_s = 0.0
    held = chat.transport = _HeldReply()  # nothing answers message 10
    chat.cfg.exec_cfg = replace(chat.cfg.exec_cfg, transport=held)
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: Any):
        yield _in_topic("/beta /gamma", 10)
        await anyio.wait_all_tasks_blocked()
        yield _in_topic(command, 11)
        while not any(NOT_SWITCHED in text for text in chat.said):
            await anyio.sleep(0.01)
        held.release.set()
        yield _in_topic("/ping", 12)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert await chat.outcome() == ""


async def test_1959_a_switch_that_lands_as_a_settings_command_gave_up_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Topic(tmp_path, monkeypatch)
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    chat.bot.lookup_s = 0.3
    original = ChatPrefsStore.get_context
    reads: list[int] = []

    async def slow_get(self: ChatPrefsStore, chat_id: Any) -> Any:
        found = await original(self, chat_id)
        reads.append(1)
        if len(reads) == 4:  # /model's second look, once it has read the topic
            await anyio.sleep(0.4)
        return found

    monkeypatch.setattr(ChatPrefsStore, "get_context", slow_get)
    await chat.updates(
        _in_topic("/beta", 10, **GROUP),
        _in_topic("/model set some-model", 11, **GROUP),
        settle_s=0.3,
    )
    assert await chat.outcome() == ""
    assert any(NOT_SWITCHED in text for text in chat.said)


async def test_1959_text_merged_with_what_came_before_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first part was sent before its sender knew, the second after."""
    chat = Topic(tmp_path, monkeypatch)
    held = chat.transport = _HeldReply()
    chat.cfg.exec_cfg = replace(chat.cfg.exec_cfg, transport=held)
    await chat.store.set_context(CHAT, 7, RunContext(project="alpha"))

    async def poller(_cfg: Any):
        yield _in_topic("/beta /gamma", 10)
        yield _in_topic("/queue first", 11)  # sends it on its way
        await anyio.wait_all_tasks_blocked()
        held.release.set()
        await anyio.wait_all_tasks_blocked()
        yield _in_topic("/queue second", 12)
        yield _in_topic("/ping", 13)
        while not any(NOT_SWITCHED in text for text in chat.said):
            await anyio.sleep(0.01)

    with anyio.fail_after(5):
        await telegram_loop.run_main_loop(chat.cfg, poller)
    assert chat.runner.ran == []
