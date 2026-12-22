from __future__ import annotations

from collections.abc import Awaitable, Callable

import anyio
import pytest

from tests.telegram_fakes import FakeTransport
from untether import runner_bridge as rb
from untether.events import EventFactory
from untether.live_sessions import LiveSessionBackend
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken
from untether.runners.mock import Emit, ScriptRunner, Wait
from untether.transport import (
    ChannelId,
    MessageRef,
    RenderedMessage,
    SendOptions,
    current_message_kind,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("trigger", ["action", "timer"])
async def test_cancel_waits_for_in_flight_followup_progress(
    monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """A queued progress send must be adopted before the cancelled final."""
    monkeypatch.setattr(
        rb, "_TURN_LAZY_PROGRESS_S", 0.0 if trigger == "timer" else 60.0
    )
    send_started = anyio.Event()
    finish_send = anyio.Event()
    cancel_started = anyio.Event()
    never = anyio.Event()

    class DelayedTransport(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.working: list[MessageRef] = []

        async def send(
            self,
            *,
            channel_id: ChannelId,
            message: RenderedMessage,
            options: SendOptions | None = None,
        ) -> MessageRef:
            ref = await super().send(
                channel_id=channel_id, message=message, options=options
            )
            if "working" in message.text:
                self.working.append(ref)
                send_started.set()
                await finish_send.wait()
            return ref

    def no_live_backend(_engine: str) -> LiveSessionBackend | None:
        if send_started.is_set():
            cancel_started.set()
        return

    monkeypatch.setattr(rb, "live_backend", no_live_backend)
    token = ResumeToken(engine="claude", value="issue-1550")
    factory = EventFactory(engine="claude")
    action = factory.action_started(action_id="tool-1", kind="command", title="ls")
    steps = [
        Emit(factory.started(token)),
        Emit(factory.completed_ok(answer="FIRST")),
        Emit(factory.turn_started(turn=2, reason="followup")),
    ]
    if trigger == "action":
        steps.append(Emit(action))
    steps.append(Wait(never))
    transport = DelayedTransport()
    runner = ScriptRunner(steps, engine="claude", resume_value=token.value)
    running: dict[MessageRef, rb.RunningTask] = {}

    async def cancel_while_send_waits() -> None:
        await send_started.wait()
        (_, task), *_ = rb.unique_running_tasks(running)
        task.cancel_requested.set()
        await cancel_started.wait()
        await anyio.lowlevel.checkpoint()
        finish_send.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel_while_send_waits)
            await rb.handle_message(
                rb.ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=True,
                ),
                runner=runner,
                incoming=rb.IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )

    assert len(transport.working) == 1
    turn_ref = transport.working[0]
    cancelled = [c for c in transport.edit_calls if "cancelled" in c["message"].text]
    assert [c["ref"] for c in cancelled] == [turn_ref]
    assert not any("cancelled" in c["message"].text for c in transport.send_calls)
    assert turn_ref not in running


async def test_followup_progress_uses_its_own_outbox_category() -> None:
    class RecordingTransport(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.kinds: list[str | None] = []

        async def send(
            self,
            *,
            channel_id: ChannelId,
            message: RenderedMessage,
            options: SendOptions | None = None,
        ) -> MessageRef:
            self.kinds.append(current_message_kind())
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

    transport = RecordingTransport()
    cfg = rb.ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    tracker = rb.ProgressTracker(engine="claude")
    reply_to = MessageRef(channel_id=1, message_id=10)
    await rb.send_initial_progress(
        cfg, channel_id=1, reply_to=reply_to, label="starting", tracker=tracker
    )
    await rb.send_initial_progress(
        cfg,
        channel_id=1,
        reply_to=reply_to,
        label="working",
        tracker=tracker,
        followup_progress=True,
    )
    assert transport.kinds[0] == "progress"
    assert transport.kinds[-1] == "followup_progress"


async def test_close_waits_for_in_flight_progress_before_error_final() -> None:
    """Every run-end reason must preserve progress ownership until creation
    finishes; otherwise a crash can orphan the same message as /cancel."""
    create_started = anyio.Event()
    release_create = anyio.Event()
    close_started = anyio.Event()
    delivered_refs: list[MessageRef | None] = []
    closed: list[int] = []

    async def create_progress(ctx: rb._TurnCtx) -> None:
        create_started.set()
        await release_create.wait()
        ctx.progress_ref = MessageRef(channel_id=1, message_id=99)

    async def close_progress(ctx: rb._TurnCtx) -> None:
        closed.append(ctx.turn)

    async def deliver(_completed: CompletedEvent, ctx: rb._TurnCtx) -> None:
        delivered_refs.append(ctx.progress_ref)
        ctx.delivery["sent"] = True

    async def close_router() -> None:
        close_started.set()
        await router.aclose("error")

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: rb.ProgressTracker(engine="claude"),
        create_progress=create_progress,
        close_progress=close_progress,
        deliver=deliver,
        default_reply_to=MessageRef(channel_id=1, message_id=10),
        followup_notify=False,
    )
    factory = EventFactory(engine="claude")
    action = factory.action_started(action_id="tool-1", kind="command", title="ls")

    await router.on_turn(factory.turn_started(turn=2, reason="followup"))
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(router.on_event, action)
            await create_started.wait()
            tg.start_soon(close_router)
            await close_started.wait()
            await anyio.lowlevel.checkpoint()
            delivered_before_create_finished = bool(delivered_refs)
            release_create.set()

    assert not delivered_before_create_finished
    assert delivered_refs == [MessageRef(channel_id=1, message_id=99)]
    assert closed == [2]


async def test_action_cancellation_is_not_held_by_a_stalled_progress_send() -> None:
    create_started = anyio.Event()
    release_create = anyio.Event()
    action_stopped = anyio.Event()
    action_scope = anyio.CancelScope()

    async def create_progress(_ctx: rb._TurnCtx) -> None:
        create_started.set()
        await release_create.wait()

    async def close_progress(_ctx: rb._TurnCtx) -> None:
        return None

    async def deliver(_completed: CompletedEvent, _ctx: rb._TurnCtx) -> None:
        return None

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: rb.ProgressTracker(engine="claude"),
        create_progress=create_progress,
        close_progress=close_progress,
        deliver=deliver,
        default_reply_to=MessageRef(channel_id=1, message_id=10),
        followup_notify=False,
    )
    factory = EventFactory(engine="claude")
    action = factory.action_started(action_id="tool-1", kind="command", title="ls")

    async def run_action() -> None:
        with action_scope:
            await router.on_event(action)
        action_stopped.set()

    await router.on_turn(factory.turn_started(turn=2, reason="followup"))
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_action)
            await create_started.wait()
            action_scope.cancel()
            with anyio.move_on_after(0.5):
                await action_stopped.wait()
            stopped_before_send_completed = action_stopped.is_set()
            release_create.set()

    assert stopped_before_send_completed


async def test_cancelled_final_keeps_existing_placeholder_after_create_cancelled() -> (
    None
):
    create_started = anyio.Event()
    never = anyio.Event()
    action_done = anyio.Event()
    action_scope = anyio.CancelScope()
    placeholder = MessageRef(channel_id=1, message_id=99)
    delivered: list[MessageRef | None] = []
    closed: list[int] = []

    async def create(_ctx: rb._TurnCtx) -> None:
        create_started.set()
        await never.wait()

    async def close(ctx: rb._TurnCtx) -> None:
        closed.append(ctx.turn)

    async def deliver(_completed: CompletedEvent, _ctx: rb._TurnCtx) -> None:
        raise AssertionError("cancelled delivery should succeed")

    async def cancel(ctx: rb._TurnCtx) -> None:
        delivered.append(ctx.progress_ref)
        ctx.delivery["sent"] = True

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: rb.ProgressTracker(engine="claude"),
        create_progress=create,
        close_progress=close,
        deliver=deliver,
        default_reply_to=MessageRef(channel_id=1, message_id=10),
        followup_notify=False,
        anchor_for=lambda _uuid: (MessageRef(channel_id=1, message_id=10), placeholder),
        deliver_cancelled=cancel,
    )
    factory = EventFactory(engine="claude")
    await router.on_turn(
        factory.turn_started(turn=2, reason="followup", command_uuid="placeholder")
    )

    async def run_action() -> None:
        with action_scope:
            await router.on_event(
                factory.action_started(action_id="tool-1", kind="command", title="ls")
            )
        action_done.set()

    with anyio.fail_after(2):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_action)
            await create_started.wait()
            action_scope.cancel()
            await action_done.wait()
            await router.aclose("cancel")

    assert delivered == [placeholder]
    assert closed == [2]


async def test_cancel_delivery_failure_falls_back_once_under_concurrent_close() -> None:
    delivery_started = anyio.Event()
    release_delivery = anyio.Event()
    finals: list[bool] = []
    closed: list[int] = []

    async def create(_ctx: rb._TurnCtx) -> None:
        return None

    async def close(ctx: rb._TurnCtx) -> None:
        closed.append(ctx.turn)

    async def deliver(completed: CompletedEvent, ctx: rb._TurnCtx) -> None:
        finals.append(completed.ok)
        ctx.delivery["sent"] = True

    async def deliver_cancelled(_ctx: rb._TurnCtx) -> None:
        delivery_started.set()
        await release_delivery.wait()
        raise RuntimeError("cancel delivery failed")

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: rb.ProgressTracker(engine="claude"),
        create_progress=create,
        close_progress=close,
        deliver=deliver,
        default_reply_to=MessageRef(channel_id=1, message_id=10),
        followup_notify=False,
        deliver_cancelled=deliver_cancelled,
    )
    await router.on_turn(
        EventFactory(engine="claude").turn_started(turn=2, reason="followup")
    )
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(router.aclose, "cancel")
            await delivery_started.wait()
            tg.start_soon(router.aclose, "cancel")
            release_delivery.set()
    await router.aclose("cancel")

    assert finals == [False]
    assert closed == [2]


def _router(
    create: Callable[[rb._TurnCtx], Awaitable[None]],
    cancelled: list[MessageRef | None],
) -> rb.FollowupTurnRouter:
    async def close(_ctx: rb._TurnCtx) -> None:
        return None

    async def deliver(_completed: CompletedEvent, _ctx: rb._TurnCtx) -> None:
        raise AssertionError("the cancelled card should be delivered")

    async def deliver_cancelled(ctx: rb._TurnCtx) -> None:
        assert [a.action.title for a in ctx.tracker.snapshot().actions] == ["ls"]
        cancelled.append(ctx.progress_ref)
        ctx.delivery["sent"] = True

    return rb.FollowupTurnRouter(
        new_tracker=lambda: rb.ProgressTracker(engine="claude"),
        create_progress=create,
        close_progress=close,
        deliver=deliver,
        default_reply_to=MessageRef(channel_id=1, message_id=10),
        followup_notify=False,
        deliver_cancelled=deliver_cancelled,
    )


async def test_cancel_stops_the_engine_while_the_progress_send_is_stalled() -> None:
    """A /cancel must end the event pull (and so the engine) at once; the
    stalled send is adopted later, by the close."""
    create_started = anyio.Event()
    release_create = anyio.Event()
    engine_stopped = anyio.Event()
    engine_scope = anyio.CancelScope()
    cancelled: list[MessageRef | None] = []
    ref = MessageRef(channel_id=1, message_id=99)

    async def create(ctx: rb._TurnCtx) -> None:
        create_started.set()
        await release_create.wait()
        ctx.progress_ref = ref

    router = _router(create, cancelled)
    factory = EventFactory(engine="claude")
    action = factory.action_started(action_id="tool-1", kind="command", title="ls")

    async def pull_events() -> None:
        with engine_scope:
            await router.on_event(action)
        engine_stopped.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            router.bind_task_group(tg)
            await router.on_turn(factory.turn_started(turn=2, reason="followup"))
            tg.start_soon(pull_events)
            await create_started.wait()
            engine_scope.cancel()
            with anyio.move_on_after(0.5):
                await engine_stopped.wait()
            stopped_while_stalled = engine_stopped.is_set()
            tg.start_soon(router.aclose, "cancel")
            await anyio.lowlevel.checkpoint()
            assert cancelled == []
            release_create.set()

    assert stopped_while_stalled
    assert cancelled == [ref]


async def test_long_stall_still_shows_an_open_turns_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a closing turn gives up on its progress message: an approval
    request waits on that message, so an open turn must get it however long
    Telegram stalls."""
    monkeypatch.setattr(rb, "_TURN_PROGRESS_CLOSE_WAIT_S", 0.05)

    async def create(ctx: rb._TurnCtx) -> None:
        await anyio.sleep(0.3)
        ctx.progress_ref = MessageRef(channel_id=1, message_id=99)

    router = _router(create, [])
    factory = EventFactory(engine="claude")
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            router.bind_task_group(tg)
            await router.on_turn(factory.turn_started(turn=2, reason="followup"))
            await router.on_event(
                factory.action_started(action_id="tool-1", kind="warning", title="ls")
            )
            assert router.current is not None
            assert router.current.progress_ref is not None
            tg.cancel_scope.cancel()


async def test_close_gives_up_on_a_stalled_progress_and_starts_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run-end close has its own limit, so a stall must leave it time to
    deliver, even with a second progress request queued ahead of it."""
    monkeypatch.setattr(rb, "_TURN_LAZY_PROGRESS_S", 0.0)
    monkeypatch.setattr(rb, "_TURN_PROGRESS_CLOSE_WAIT_S", 0.05)
    create_started = anyio.Event()
    creates = 0
    cancelled: list[MessageRef | None] = []

    async def create(_ctx: rb._TurnCtx) -> None:
        nonlocal creates
        creates += 1
        create_started.set()
        await anyio.sleep_forever()

    router = _router(create, cancelled)
    factory = EventFactory(engine="claude")
    engine_scope = anyio.CancelScope()

    async def pull_events() -> None:
        with engine_scope:
            await router.on_event(
                factory.action_started(action_id="tool-1", kind="command", title="ls")
            )

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            router.bind_task_group(tg)
            await router.on_turn(factory.turn_started(turn=2, reason="followup"))
            await create_started.wait()
            tg.start_soon(pull_events)
            await anyio.wait_all_tasks_blocked()
            engine_scope.cancel()
            await router.aclose("cancel")

    assert creates == 1
    assert cancelled == [None]
