"""#1921: in a busy group the buttons of an approval or a question go before the
deletes of short-lived messages, on the real outbox.

The buttons are an edit of the run's card. A run that waited in the queue first
turns its "queued" card into "starting" (a live session's follow-up into
"working"), and the card's loop waits for that edit."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import anyio
import pytest

from tests.telegram_fakes import FakeBot
from untether.events import EventFactory
from untether.model import CompletedEvent, ResumeToken, TurnEvent, UntetherEvent
from untether.runner_bridge import (
    ExecBridgeConfig,
    IncomingMessage,
    handle_message,
    register_followup_anchor,
)
from untether.runners.mock import MockRunner
from untether.telegram.bridge import TelegramPresenter, TelegramTransport
from untether.telegram.client import TelegramClient
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio

GROUP = -100123
OLD = range(200, 212)  # a dozen "Approved …" notes of runs that have ended
TOKEN = ResumeToken("claude", "sess-1921")


class _Asks(MockRunner):
    """Asks for approval at once: in its first turn, or in a follow-up turn."""

    def __init__(self, *, followup: bool) -> None:
        super().__init__(engine="claude")
        self.followup = followup
        self.asked, self.answered = anyio.Event(), anyio.Event()
        self.turn_over = anyio.Event()

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        factory = EventFactory("claude")
        yield factory.started(TOKEN, title="t")
        if self.followup:
            yield CompletedEvent(engine="claude", resume=TOKEN, ok=True, answer="one")
            await self.turn_over.wait()
            yield TurnEvent(
                engine="claude",
                phase="started",
                turn=2,
                reason="followup",
                command_uuid="u-1921",
            )
        self.asked.set()
        yield factory.action_started(
            action_id="ask",
            kind="warning",
            title="Write x.txt",
            detail={
                "request_id": "r-1921",
                "inline_keyboard": {
                    "buttons": [[{"text": "Approve", "callback_data": "x"}]]
                },
            },
        )
        await self.answered.wait()
        if self.followup:
            yield TurnEvent(
                engine="claude", phase="completed", turn=2, ok=True, answer="two"
            )
        else:
            yield CompletedEvent(engine="claude", resume=TOKEN, ok=True, answer="one")


@pytest.mark.parametrize("followup", [False, True])
async def test_1921_the_buttons_do_not_wait_for_the_clean_up(followup: bool) -> None:
    bot = FakeBot()
    done: list[str] = []
    buttons = anyio.Event()
    edit, delete = bot.edit_message_text, bot.delete_message

    async def edit_message_text(*args: Any, **kwargs: Any) -> Any:
        markup = kwargs.get("reply_markup") or {}
        rows = markup.get("inline_keyboard") or []
        asks = any(b["text"] == "Approve" for row in rows for b in row)
        done.append("buttons" if asks else "edit")
        if asks:
            buttons.set()
        return await edit(*args, **kwargs)

    async def delete_message(chat_id: int, message_id: int) -> bool:
        done.append("clean-up" if message_id in OLD else "delete")
        return await delete(chat_id, message_id)

    bot.edit_message_text = edit_message_text  # type: ignore[method-assign]
    bot.delete_message = delete_message  # type: ignore[method-assign]
    client = TelegramClient(client=bot, group_chat_rps=20)
    transport = TelegramTransport(client)
    runner = _Asks(followup=followup)
    card = MessageRef(channel_id=GROUP, message_id=77)

    async def clean_up() -> None:
        done.clear()
        for message_id in OLD:
            await client.delete_message(GROUP, message_id, wait=False)

    async def run() -> None:
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=TelegramPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=GROUP, message_id=5, text="hi"),
            resume_token=TOKEN,
            running_tasks={},
            progress_ref=None if followup else card,
        )

    await client._outbox.ensure_worker()  # outside the scope below
    try:
        with anyio.fail_after(15):
            async with anyio.create_task_group() as tg:
                if not followup:
                    await clean_up()
                tg.start_soon(run)
                if followup:
                    while not any("one" in c["text"] for c in bot.send_calls):
                        await anyio.sleep(0.01)
                    register_followup_anchor(
                        "u-1921",
                        session_id=TOKEN.value,
                        reply_to=MessageRef(channel_id=GROUP, message_id=6),
                        placeholder=card,
                    )
                    await clean_up()
                    runner.turn_over.set()
                await runner.asked.wait()
                await buttons.wait()
                before = done[: done.index("buttons")]
                runner.answered.set()
    finally:
        await client.close()
    # At most the one that had the slot already, and one more beside it.
    assert before.count("clean-up") <= 2, done
