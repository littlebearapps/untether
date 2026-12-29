"""#1918: background work of a session with other settings stops when the new
prompt is taken, not once its queued card is out (a busy group paces those)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from tests.test_new_drops_queue import CHAT, _msg
from untether.markdown import MarkdownPresenter
from untether.model import ResumeToken
from untether.runner_bridge import ExecBridgeConfig, RunningTask
from untether.runners import claude as claude_mod
from untether.runners.claude import ClaudeStreamState, LiveSession
from untether.runners.mock import Return, ScriptRunner
from untether.runners.run_options import EngineRunOptions
from untether.scheduler import ThreadScheduler
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime

pytestmark = pytest.mark.anyio

SID = "conv-0"
CARD = MessageRef(channel_id=CHAT, message_id=500)


@pytest.mark.parametrize("case", ["settings", "reply", "starting", "same", "in_line"])
async def test_the_stop_does_not_wait_for_the_queued_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    state_path = tmp_path / "untether.toml"
    store = ChatSessionStore(resolve_sessions_path(state_path))
    await store.set_session_resume(CHAT, None, ResumeToken("claude", SID))
    state = ClaudeStreamState()
    state.live_mode, state.completed_turns, state.turn_open = True, 1, False
    if case != "same":
        state.spawn_run_options = EngineRunOptions(permission_mode="acceptEdits")
    live = LiveSession(session_id=SID, state=state, stdin=None)
    monkeypatch.setitem(claude_mod._LIVE_SESSIONS, SID, live)
    if case == "in_line":  # it was sent under the old settings and goes first
        monkeypatch.setattr(ThreadScheduler, "has_unstarted", lambda *_: True)

    closed: list[tuple[str, dict[str, Any]]] = []
    card_held, card_out = anyio.Event(), anyio.Event()

    async def close(_sid: str, reason: str, **kw: Any) -> bool:
        closed.append((reason, kw))
        live.closing = True
        claude_mod._LIVE_SESSIONS.pop(SID, None)
        return True

    monkeypatch.setattr(claude_mod, "close_live_session", close)

    class Paced(FakeTransport):
        async def send(self, **kw: Any) -> MessageRef:
            if "queued" in kw["message"].text:
                card_held.set()
                await card_out.wait()
            return await super().send(**kw)

    transport = Paced()
    runner = ScriptRunner([Return(answer="ok")], engine="claude", resume_value=SID)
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
        session_mode="chat",
    )
    stops_early = case in ("settings", "reply")
    before_card: list[str] = []
    running: dict[MessageRef, RunningTask] = {}

    async def poller(_cfg: TelegramBridgeConfig):
        reply_to = {}
        if case in ("reply", "starting"):  # to the answer of the run that is still open
            reply_to = {"reply_to_message_id": CARD.message_id}
        yield _msg("B", 11, **reply_to)
        if case != "starting":  # that one waits for the other run's session
            await card_held.wait()
        if stops_early:
            while not closed:
                await anyio.sleep(0.01)
        else:
            await anyio.sleep(0.4)  # nothing to wait for: it is not to happen
        before_card.extend(reason for reason, _ in closed)
        card_out.set()
        await anyio.sleep(0.3)
        running.pop(CARD, None)

    if case in ("reply", "starting"):
        task = RunningTask()
        if case == "reply":  # else: another run, which has no session yet
            task.resume = ResumeToken("claude", SID)
            task.resume_ready.set()
        real = telegram_loop.ResumeResolver

        def resolver(**kw: Any) -> Any:
            nonlocal running
            running = kw["running_tasks"]
            running[CARD] = task
            return real(**kw)

        monkeypatch.setattr(telegram_loop, "ResumeResolver", resolver)

    with anyio.fail_after(20):
        await telegram_loop.run_main_loop(cfg, poller)

    assert before_card == (["options_changed"] if stops_early else [])
    if stops_early:
        # Never a turn that is working: that one is the queue's to wait for.
        assert closed[0][1]["only_if_idle"] is True
    # In line, it is the queue that closes it, once the message's turn comes.
    in_the_end = [] if case in ("same", "starting") else ["options_changed"]
    assert [reason for reason, _ in closed] == in_the_end
