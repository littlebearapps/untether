"""Tests for per-chat drain notifications during graceful shutdown."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from untether.context import RunContext
from untether.model import ResumeToken
from untether.runner_bridge import RunningTask
from untether.telegram.loop import _notify_drain_start, _notify_drain_timeout
from untether.transport import MessageRef, RenderedMessage, SendOptions


@dataclass
class FakeTransport:
    send_calls: list[dict] = field(default_factory=list)
    _fail_channels: set[int] = field(default_factory=set)

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef:
        if int(channel_id) in self._fail_channels:
            raise RuntimeError("transport error")
        ref = MessageRef(channel_id=channel_id, message_id=1)
        self.send_calls.append(
            {
                "channel_id": channel_id,
                "text": message.text,
                "thread_id": options.thread_id if options is not None else None,
            }
        )
        return ref


def _make_tasks(*channel_ids: int) -> dict[MessageRef, RunningTask]:
    """Create running_tasks dict with the given channel IDs."""
    tasks: dict[MessageRef, RunningTask] = {}
    for i, cid in enumerate(channel_ids):
        ref = MessageRef(channel_id=cid, message_id=i + 100)
        tasks[ref] = RunningTask()
    return tasks


def _make_topic_tasks(
    *targets: tuple[int, int | None],
) -> dict[MessageRef, RunningTask]:
    """Create running_tasks with explicit (channel_id, thread_id) targets."""
    tasks: dict[MessageRef, RunningTask] = {}
    for i, (cid, tid) in enumerate(targets):
        ref = MessageRef(channel_id=cid, message_id=i + 100, thread_id=tid)
        tasks[ref] = RunningTask()
    return tasks


class TestNotifyDrainStart:
    @pytest.mark.anyio
    async def test_sends_to_each_active_chat(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111, 222, 333)

        await _notify_drain_start(transport, tasks)

        channel_ids = [c["channel_id"] for c in transport.send_calls]
        assert sorted(channel_ids) == [111, 222, 333]

    @pytest.mark.anyio
    async def test_deduplicates_same_channel(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111, 111, 222)

        await _notify_drain_start(transport, tasks)

        channel_ids = [c["channel_id"] for c in transport.send_calls]
        assert sorted(channel_ids) == [111, 222]

    @pytest.mark.anyio
    async def test_message_text_contains_restarting(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111)

        await _notify_drain_start(transport, tasks)

        assert len(transport.send_calls) == 1
        text = transport.send_calls[0]["text"]
        assert "Restarting" in text
        assert "waiting" in text.lower()

    @pytest.mark.anyio
    async def test_transport_error_swallowed(self) -> None:
        transport = FakeTransport(_fail_channels={111})
        tasks = _make_tasks(111, 222)

        # Should not raise despite transport error on channel 111
        await _notify_drain_start(transport, tasks)

        # Channel 222 should still be notified
        channel_ids = [c["channel_id"] for c in transport.send_calls]
        assert channel_ids == [222]

    @pytest.mark.anyio
    async def test_empty_running_tasks(self) -> None:
        transport = FakeTransport()
        await _notify_drain_start(transport, {})
        assert transport.send_calls == []


class TestNotifyDrainTimeout:
    @pytest.mark.anyio
    async def test_sends_to_each_remaining_chat(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111, 222)

        await _notify_drain_timeout(transport, tasks, remaining=2)

        channel_ids = [c["channel_id"] for c in transport.send_calls]
        assert sorted(channel_ids) == [111, 222]

    @pytest.mark.anyio
    async def test_deduplicates_same_channel(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111, 111, 111)

        await _notify_drain_timeout(transport, tasks, remaining=3)

        assert len(transport.send_calls) == 1
        assert transport.send_calls[0]["channel_id"] == 111

    @pytest.mark.anyio
    async def test_message_contains_remaining_count(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111)

        await _notify_drain_timeout(transport, tasks, remaining=3)

        text = transport.send_calls[0]["text"]
        assert "3 run(s) interrupted" in text

    @pytest.mark.anyio
    async def test_message_contains_resume_hint(self) -> None:
        transport = FakeTransport()
        tasks = _make_tasks(111)

        await _notify_drain_timeout(transport, tasks, remaining=1)

        text = transport.send_calls[0]["text"]
        assert "session is saved" in text
        # #1159: no engine known for the run -> neutral wording, never /claude.
        assert "/claude" not in text
        assert "resume by sending a new message." in text

    @pytest.mark.anyio
    async def test_resume_hint_names_the_runs_engine(self) -> None:
        """#1159: a Codex chat is told /codex, never /claude."""
        transport = FakeTransport()
        ref = MessageRef(channel_id=111, message_id=100)
        tasks = {ref: RunningTask(engine="codex")}

        await _notify_drain_timeout(transport, tasks, remaining=1)

        text = transport.send_calls[0]["text"]
        assert "starting /codex." in text
        assert "/claude" not in text

    @pytest.mark.anyio
    async def test_resume_hint_prefers_the_resume_tokens_engine(self) -> None:
        transport = FakeTransport()
        ref = MessageRef(channel_id=111, message_id=100)
        tasks = {
            ref: RunningTask(resume=ResumeToken(engine="pi", value="s1"), engine="pi")
        }

        await _notify_drain_timeout(transport, tasks, remaining=1)

        assert "starting /pi." in transport.send_calls[0]["text"]

    @pytest.mark.anyio
    async def test_each_chat_gets_its_own_engine(self) -> None:
        transport = FakeTransport()
        tasks = {
            MessageRef(channel_id=111, message_id=100): RunningTask(engine="claude"),
            MessageRef(channel_id=222, message_id=101): RunningTask(
                engine="antigravity"
            ),
        }

        await _notify_drain_timeout(transport, tasks, remaining=2)

        by_chat = {c["channel_id"]: c["text"] for c in transport.send_calls}
        assert "starting /claude." in by_chat[111]
        assert "starting /antigravity." in by_chat[222]
        assert "/claude" not in by_chat[222]

    @pytest.mark.anyio
    async def test_transport_error_swallowed(self) -> None:
        transport = FakeTransport(_fail_channels={222})
        tasks = _make_tasks(111, 222)

        await _notify_drain_timeout(transport, tasks, remaining=2)

        channel_ids = [c["channel_id"] for c in transport.send_calls]
        assert channel_ids == [111]

    @pytest.mark.anyio
    async def test_empty_running_tasks(self) -> None:
        transport = FakeTransport()
        await _notify_drain_timeout(transport, {}, remaining=0)
        assert transport.send_calls == []


class TestNotifyDrainTimeoutTriggerRuns:
    """#1515: a cron or webhook run has nobody to "send a new message"."""

    @pytest.mark.anyio
    async def test_cron_run_says_it_runs_at_its_next_slot(self) -> None:
        transport = FakeTransport()
        ref = MessageRef(channel_id=111, message_id=100)
        ctx = RunContext(trigger_source="cron:compilar-daily")
        tasks = {ref: RunningTask(context=ctx, engine="claude")}

        await _notify_drain_timeout(transport, tasks, remaining=1)

        text = transport.send_calls[0]["text"]
        assert "1 run(s) interrupted" in text
        assert (
            "Scheduled run compilar-daily was stopped by a restart and won't be"
            " retried; a repeating schedule runs again at its next slot."
        ) in text
        assert "send" not in text and "/claude" not in text

    @pytest.mark.anyio
    async def test_webhook_run_says_it_wont_be_retried(self) -> None:
        transport = FakeTransport()
        ref = MessageRef(channel_id=111, message_id=100)
        tasks = {ref: RunningTask(context=RunContext(trigger_source="webhook:gh"))}

        await _notify_drain_timeout(transport, tasks, remaining=1)

        text = transport.send_calls[0]["text"]
        assert "Webhook run gh was stopped by a restart and won't be retried." in text
        assert "send" not in text

    @pytest.mark.anyio
    async def test_human_run_in_the_same_chat_keeps_the_resume_hint(self) -> None:
        transport = FakeTransport()
        tasks = {
            MessageRef(channel_id=111, message_id=100): RunningTask(
                context=RunContext(trigger_source="cron:c")
            ),
            MessageRef(channel_id=111, message_id=101): RunningTask(),
            MessageRef(channel_id=222, message_id=102): RunningTask(
                context=RunContext(trigger_source="at:tok")
            ),
        }

        await _notify_drain_timeout(transport, tasks, remaining=3)

        by_chat = {c["channel_id"]: c["text"] for c in transport.send_calls}
        assert "resume by sending a new message" in by_chat[111]
        # /at and loop re-fires were started by someone in the chat.
        assert "resume by sending a new message" in by_chat[222]


class TestNotifyThreadRouting:
    """#665: notices must land in the run's forum topic, not General."""

    @pytest.mark.anyio
    async def test_start_notice_routes_to_thread(self) -> None:
        transport = FakeTransport()
        tasks = _make_topic_tasks((111, 37))

        await _notify_drain_start(transport, tasks)

        assert transport.send_calls == [
            {
                "channel_id": 111,
                "text": transport.send_calls[0]["text"],
                "thread_id": 37,
            }
        ]

    @pytest.mark.anyio
    async def test_timeout_notice_routes_to_thread(self) -> None:
        transport = FakeTransport()
        tasks = _make_topic_tasks((111, 37))

        await _notify_drain_timeout(transport, tasks, remaining=1)

        assert transport.send_calls[0]["thread_id"] == 37

    @pytest.mark.anyio
    async def test_same_channel_different_topics_both_notified(self) -> None:
        transport = FakeTransport()
        tasks = _make_topic_tasks((111, 37), (111, 42))

        await _notify_drain_timeout(transport, tasks, remaining=2)

        targets = sorted(
            (c["channel_id"], c["thread_id"]) for c in transport.send_calls
        )
        assert targets == [(111, 37), (111, 42)]

    @pytest.mark.anyio
    async def test_same_topic_deduplicated(self) -> None:
        transport = FakeTransport()
        tasks = _make_topic_tasks((111, 37), (111, 37))

        await _notify_drain_start(transport, tasks)

        assert len(transport.send_calls) == 1
