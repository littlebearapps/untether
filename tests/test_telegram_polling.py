import json
import pathlib
import time

import pytest

from tests.telegram_fakes import FakeBot
from untether.telegram.api_models import (
    CallbackQuery,
    CallbackQueryMessage,
    Chat,
    Message,
    MessageReply,
    Update,
    User,
)
from untether.telegram.parsing import (
    arrival_time,
    emit_approval_ingress,
    poll_incoming,
)


class _Bot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def get_updates(
        self,
        offset: int | None,
        timeout_s: int = 50,
        allowed_updates: list[str] | None = None,
    ) -> list[Update] | None:
        _ = offset, timeout_s, allowed_updates
        self.calls += 1
        if self.calls == 1:
            return None
        return [
            Update(
                update_id=1,
                message=Message(
                    message_id=10,
                    text="hello",
                    chat=Chat(id=123, type="private"),
                    from_=User(id=9),
                ),
            )
        ]


@pytest.mark.anyio
async def test_poll_incoming_retries_on_none() -> None:
    bot = _Bot()
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    msg = None
    async for update in poll_incoming(bot, sleep=sleep):
        msg = update
        break

    assert sleeps == [2]
    assert msg is not None
    assert msg.chat_id == 123


@pytest.mark.anyio
async def test_1207_on_poll_ok_fires_only_after_a_good_poll() -> None:
    bot = _Bot()
    oks: list[int] = []

    async def sleep(_delay: float) -> None:
        assert oks == []  # the failed first poll never reports ok

    async for _update in poll_incoming(
        bot, sleep=sleep, on_poll_ok=lambda: oks.append(bot.calls)
    ):
        break

    assert oks == [2]


# --- #1462: approval.ingress -------------------------------------------------


def _ingress_lines(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    out = capsys.readouterr().out.splitlines()
    return [
        json.loads(line)
        for line in out
        if line.startswith("{") and '"approval.ingress"' in line
    ]


def _reply_update(*, chat_id: int = 123, text: str | None = "yes D-1 3f9a") -> Update:
    return Update(
        update_id=77,
        message=Message(
            message_id=11,
            chat=Chat(id=chat_id, type="private"),
            from_=User(id=9),
            date=1765170000,
            text=text,
            reply_to_message=MessageReply(message_id=5),
        ),
    )


def test_1462_reply_emits_one_record_with_the_contract_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    emit_approval_ingress(_reply_update(text="yes  D-5513 a1b2 ✅"), {123}, [9])
    assert _ingress_lines(capsys) == [
        {
            "event": "approval.ingress",
            "update_id": 77,
            "from_id": 9,
            "chat_id": 123,
            "reply_to_message_id": 5,
            "text": "yes  D-5513 a1b2 ✅",
            "date": 1765170000,
        }
    ]


def test_1462_non_reply_other_chats_and_other_senders_emit_none(
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = Update(
        update_id=1,
        message=Message(message_id=1, chat=Chat(id=123, type="private"), text="yes"),
    )
    emit_approval_ingress(plain, {123}, [9])
    emit_approval_ingress(_reply_update(chat_id=999), {123}, [9])
    # a sender outside allowed_user_ids, or no allowlist at all: nothing
    emit_approval_ingress(_reply_update(), {123}, [42])
    emit_approval_ingress(_reply_update(), {123}, None)
    assert _ingress_lines(capsys) == []


def test_1462_credentials_in_a_reply_are_still_masked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    emit_approval_ingress(_reply_update(text="token=abcdef1234567890"), None, [9])
    (record,) = _ingress_lines(capsys)
    assert "abcdef1234567890" not in record["text"]


@pytest.mark.anyio
async def test_1462_poll_loop_emits_for_a_polled_reply(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _ReplyBot(FakeBot):
        async def get_updates(self, offset, timeout_s=50, allowed_updates=None):
            _ = offset, timeout_s, allowed_updates
            return [_reply_update()]

    async for _update in poll_incoming(
        _ReplyBot(), chat_ids=[123], user_ids=lambda: (9,)
    ):
        break
    assert [r["update_id"] for r in _ingress_lines(capsys)] == [77]


def test_1462_record_is_written_only_from_the_getupdates_loop() -> None:
    """Trigger, webhook, cron and handle.incoming paths must not reach it: the
    only call site in src/ is poll_incoming."""
    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "untether"
    hits = [
        (path.relative_to(src).as_posix(), line.strip())
        for path in src.rglob("*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
        if "emit_approval_ingress(" in line or '"approval.ingress"' in line
    ]
    assert sorted(hits) == [
        ("telegram/parsing.py", '"event": "approval.ingress",'),
        ("telegram/parsing.py", "def emit_approval_ingress("),
        ("telegram/parsing.py", "emit_approval_ingress("),
    ]


# --- #1818: when an update arrived -------------------------------------------


@pytest.mark.anyio
async def test_1818_a_batch_arrived_when_it_was_polled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each update is parsed only once the one before is handled, which can
    take seconds; the message had already waited at Telegram for 3 s."""
    from types import SimpleNamespace

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(time, "time", lambda: clock.now + 1_765_000_000)
    chat = Chat(id=123, type="private")

    class _Batch(FakeBot):
        async def get_updates(self, offset, timeout_s=50, allowed_updates=None):
            message = Message(message_id=1, chat=chat, text="hi", date=1_765_001_000)
            old = Message(message_id=2, chat=chat, text="hi", date=1_765_000_996)
            tap = CallbackQuery(
                id="1",
                from_=User(id=9),
                data="ia:approve:r",
                message=CallbackQueryMessage(message_id=3, chat=chat),
            )
            return [
                Update(update_id=1, message=message),
                Update(update_id=2, message=old),
                Update(update_id=3, callback_query=tap),
            ]

    arrived = []
    async for update in poll_incoming(_Batch()):
        arrived.append(update.received_at)
        clock.now += 5  # a slow handler
        if len(arrived) == 3:
            break
    assert arrived == [1000.0, 997.0, 1000.0]


def test_1818_a_wrong_clock_moves_an_arrival_only_so_far(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(time, "time", lambda: 50_000.0)
    assert arrival_time(None, 999.0) == 999.0
    assert arrival_time(50_400, 999.0) == 999.0  # never later than its receipt
    assert arrival_time(10, 999.0) == 939.0
