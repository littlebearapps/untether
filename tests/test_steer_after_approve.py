"""#1822: a message sent before a Claude plan was approved never joins the turn
that carries the plan out, however long it was on its way.

The real update loop, the real ``ClaudeRunner`` and a control-channel fake CLI
that writes what each turn acts on to disk.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeTransport, _make_router
from tests.test_live_session_harness import (  # noqa: F401 — fixture
    FAKE_CLI,
    _isolate,
    _LiveRunner,
    _watchdog,
)
from tests.test_settings_barrier import CHAT, DOC, _msg, _UploadBot
from untether.config import ProjectConfig, ProjectsConfig
from untether.markdown import MarkdownPresenter
from untether.runner_bridge import ExecBridgeConfig
from untether.runners import claude as claude_mod
from untether.settings import TelegramFilesSettings
from untether.telegram import settings_barrier
from untether.telegram import steer as steer_mod
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.steer import STEERED_ACK, fallback_notice
from untether.telegram.types import (
    TelegramCallbackQuery,
    TelegramIncomingMessage,
    TelegramVoice,
)
from untether.transport_runtime import TransportRuntime

pytestmark = pytest.mark.anyio


class _PlanRunner(_LiveRunner):
    def env(self, *, state: Any) -> dict[str, str] | None:
        base = super().env(state=state) or {}
        return {
            **base,
            "FAKE_CLAUDE_START_MODE": "plan",
            "FAKE_CLAUDE_STEER_WAIT_S": "1.5",
        }


SLIP = "also create slip.txt"
SID = "fake-live-session"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "plan_card")
    steer_mod._NOTICED.clear()
    yield
    steer_mod._NOTICED.clear()
    settings_barrier._IN_FLIGHT.clear()


async def _wait(predicate: Callable[[], Any]) -> None:
    with anyio.fail_after(12):
        while not predicate():
            await anyio.sleep(0.01)


def _pending(n: int) -> bool:
    return f"req-plan-{n}" in claude_mod._REQUEST_TO_SESSION


def _tap(action: str, n: int) -> TelegramCallbackQuery:
    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=CHAT,
        message_id=900 + n,
        callback_query_id=f"q-{action}-{n}",
        data=f"claude_control:{action}:req-plan-{n}",
        sender_id=CHAT,
    )


class _Chat:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "proj"
        self.dir.mkdir()
        self.transport = FakeTransport()

    def read(self, name: str) -> str:
        path = self.dir / name
        return path.read_text() if path.exists() else ""

    def texts(self) -> list[str]:
        return [c["message"].text for c in self.transport.send_calls]

    async def drive(self, script: Callable[[], AsyncIterator[Any]]) -> None:
        project = ProjectConfig("p", self.dir, Path(".w"))
        runner = _PlanRunner(claude_cmd=str(FAKE_CLI), permission_mode="plan")
        cfg = TelegramBridgeConfig(
            bot=_UploadBot(),
            runtime=TransportRuntime(
                router=_make_router(runner),
                projects=ProjectsConfig({"p": project}, "p"),
                config_path=self.dir.parent / "untether.toml",
            ),
            chat_id=CHAT,
            startup_msg="",
            exec_cfg=ExecBridgeConfig(
                transport=self.transport,
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            forward_coalesce_s=0.3,
            media_group_debounce_s=0.1,
            session_mode="chat",
            followup_mode="steer",
            files=TelegramFilesSettings(enabled=True, auto_put_mode="prompt"),
        )

        async def poller(_cfg: TelegramBridgeConfig):
            yield _msg("plan something", 10)
            await _wait(lambda: _pending(1))
            async for update in script():
                yield update

        with anyio.fail_after(30):
            await telegram_loop.run_main_loop(cfg, poller)


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Chat:
    _watchdog(monkeypatch, post_result_limbo_grace=1.0)
    return _Chat(tmp_path)


WAYS = ["plain", "steer", "merged", "voice", "forwards", "upload", "album", "settings"]


def _updates(way: str, text: str = SLIP) -> list[TelegramIncomingMessage]:
    msg = _msg(text, 20)
    if way == "steer":
        return [replace(msg, text=f"/steer {text}")]
    if way == "voice":
        return [replace(msg, text="", voice=TelegramVoice("v", None, None, None, {}))]
    if way == "forwards":
        forwarded = {"forward_origin": {"type": "user"}, "forward_date": 1}
        return [msg, replace(_msg("forwarded text", 21), raw=forwarded)]
    if way == "upload":
        return [replace(msg, document=DOC)]
    if way == "album":
        return [
            replace(msg, document=DOC, media_group_id="a"),
            replace(_msg("", 21), document=DOC, media_group_id="a"),
        ]
    return [msg]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("card", ["plan", "outline"])
async def test_a_message_sent_before_approve_never_joins_the_approved_turn(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch, way: str, card: str
) -> None:
    """The tap lands while the message is still on its way."""
    approved = anyio.Event()

    async def transcribe(**_: Any) -> str:
        await approved.wait()
        return SLIP

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)

    async def script():
        n = 1
        landed = None
        if card == "outline":
            yield _tap("discuss", 1)
            await _wait(lambda: _pending(2))
            n = 2
        if way == "settings":  # an earlier settings command is still landing
            landed = settings_barrier.announce(CHAT, 19, "planmode")
        for update in _updates(way):
            yield update
        yield _tap("approve", n)
        await _wait(lambda: (chat.dir / "approved.txt").exists())
        if way == "merged":  # with one sent after the Approve
            yield _msg("thanks", 21)
        approved.set()
        await anyio.sleep(0.05)
        if landed is not None:
            landed()
        await _wait(lambda: chat.read("own_turn.txt"))

    await chat.drive(script)
    assert chat.read("approved_turn.txt") == ""  # nothing but the plan
    own = chat.read("own_turn.txt")
    assert SLIP in own
    assert own.startswith("plan: ")  # planned again, with a card of its own
    said = fallback_notice("plan_approved", "claude")
    # An upload or a forward batch always queues, with nothing to explain.
    expected = 0 if way in ("forwards", "upload", "album") else 1
    assert chat.texts().count(said) == expected
    assert STEERED_ACK not in chat.texts()


@pytest.mark.parametrize("way", ["plain", "steer", "voice"])
async def test_a_message_sent_after_the_approval_still_steers(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    async def transcribe(**_: Any) -> str:
        return SLIP

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)

    async def script():
        yield _tap("approve", 1)
        await _wait(lambda: (chat.dir / "approved.txt").exists())
        for update in _updates(way):
            yield update
        await _wait(lambda: chat.read("approved_turn.txt"))

    await chat.drive(script)
    assert SLIP in chat.read("approved_turn.txt")
    assert chat.read("own_turn.txt") == ""
    assert chat.texts().count(STEERED_ACK) == 1


@pytest.mark.parametrize("way", ["plain", "steer"])
@pytest.mark.parametrize("verdict", ["deny", "discuss"])
async def test_a_message_sent_before_another_verdict_runs_nothing_unapproved(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch, way: str, verdict: str
) -> None:
    """After Deny the message is the next turn. After Pause & Outline it waits
    for the outline card, and that one's Approve."""

    refused: list[str] = []  # by the guard this is about
    pending = claude_mod.plan_approval_pending

    def spy(session_id: str) -> bool:
        if waiting := pending(session_id):
            refused.append(session_id)
        return waiting

    monkeypatch.setattr(claude_mod, "plan_approval_pending", spy)

    async def script():
        for update in _updates(way):
            yield update
        yield _tap(verdict, 1)
        if verdict == "discuss":
            await _wait(lambda: _pending(2) and refused)
            assert not (chat.dir / "approved.txt").exists()
            yield _tap("approve", 2)
        await _wait(lambda: chat.read("own_turn.txt"))

    await chat.drive(script)
    assert chat.read("approved_turn.txt") == ""
    assert (chat.dir / "approved.txt").exists() is (verdict == "discuss")
    assert chat.read("own_turn.txt").startswith("plan: ")


async def test_the_approve_of_an_earlier_plan_leaves_later_messages_alone(
    chat: _Chat,
) -> None:
    """Only messages older than the approval are held out of the turn."""
    seen: list[float | None] = []

    async def script():
        yield _tap("approve", 1)
        await _wait(lambda: (chat.dir / "approved.txt").exists())
        live = claude_mod._LIVE_SESSIONS[SID]
        at = live.state.plan_approved_at
        seen.append(at)
        assert at is not None
        steer = claude_mod.steer_into_session
        assert (
            await steer(SID, "a", command_uuid="u1", received_at=at) == "plan_approved"
        )
        assert await steer(SID, "b", command_uuid="u2", received_at=at + 1) == "steered"
        assert await steer(SID, "c", command_uuid="u3") == "steered"
        return
        yield

    await chat.drive(script)
    assert seen
    assert chat.read("approved_turn.txt").split() == ["b", "c"]
