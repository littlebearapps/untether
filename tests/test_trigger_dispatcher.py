"""Tests for the trigger dispatcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import anyio
import pytest

from untether.context import RunContext
from untether.transport import MessageRef, RenderedMessage, SendOptions
from untether.triggers.dispatcher import TriggerDispatcher
from untether.triggers.settings import CronConfig, WebhookConfig


@dataclass
class FakeTransport:
    """Minimal transport stub for dispatcher tests."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    _next_id: int = 1

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef:
        ref = MessageRef(channel_id=channel_id, message_id=self._next_id)
        self._next_id += 1
        self.sent.append(
            {
                "channel_id": channel_id,
                "text": message.text,
                "options": options,
                "entities": message.extra.get("entities"),
            }
        )
        return ref

    async def edit(self, *, ref, message, wait=True):
        return ref

    async def delete(self, *, ref):
        return True

    async def close(self):
        pass


@dataclass
class RunJobCapture:
    """Capture run_job calls."""

    calls: list[dict[str, Any]] = field(default_factory=list)

    async def __call__(
        self,
        chat_id: int,
        user_msg_id: int,
        text: str,
        resume_token,
        context,
        thread_id=None,
        chat_session_key=None,
        reply_ref=None,
        on_thread_known=None,
        engine_override=None,
        progress_ref=None,
    ) -> None:
        self.calls.append(
            {
                "chat_id": chat_id,
                "user_msg_id": user_msg_id,
                "text": text,
                "resume_token": resume_token,
                "context": context,
                "engine_override": engine_override,
            }
        )


def _make_webhook(**kwargs: Any) -> WebhookConfig:
    defaults = {
        "id": "test-wh",
        "path": "/hooks/test",
        "auth": "none",
        "prompt_template": "Hello",
    }
    defaults.update(kwargs)
    return WebhookConfig(**defaults)  # type: ignore[arg-type]


def _make_cron(**kwargs: Any) -> CronConfig:
    defaults = {
        "id": "test-cron",
        "schedule": "* * * * *",
        "prompt": "Run daily check",
    }
    defaults.update(kwargs)
    return CronConfig(**defaults)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_webhook_dispatch_sends_notification():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_webhook(_make_webhook(), "Test prompt")
        # Let the task group run the fire-and-forget job.
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    # Should have sent a notification message.
    assert len(transport.sent) >= 1
    assert "webhook:test-wh" in transport.sent[0]["text"]


@pytest.mark.anyio
async def test_webhook_dispatch_calls_run_job():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_webhook(_make_webhook(), "Test prompt")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert len(run_job.calls) == 1
    call = run_job.calls[0]
    assert call["chat_id"] == 100
    assert call["text"] == "Test prompt"
    assert call["resume_token"] is None


@pytest.mark.anyio
async def test_webhook_uses_custom_chat_id():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        wh = _make_webhook(chat_id=-999)
        await dispatcher.dispatch_webhook(wh, "Hello")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert run_job.calls[0]["chat_id"] == -999


@pytest.mark.anyio
async def test_webhook_with_project_creates_context():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        wh = _make_webhook(project="myapp")
        await dispatcher.dispatch_webhook(wh, "Deploy")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert isinstance(ctx, RunContext)
    assert ctx.project == "myapp"


@pytest.mark.anyio
async def test_webhook_with_engine_override():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        wh = _make_webhook(engine="claude")
        await dispatcher.dispatch_webhook(wh, "Review")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert run_job.calls[0]["engine_override"] == "claude"


@pytest.mark.anyio
async def test_cron_dispatch_sends_notification():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=200,
            task_group=tg,
        )
        await dispatcher.dispatch_cron(_make_cron())
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert len(transport.sent) >= 1
    assert "cron:test-cron" in transport.sent[0]["text"]


@pytest.mark.anyio
async def test_cron_dispatch_calls_run_job():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=200,
            task_group=tg,
        )
        cron = _make_cron(project="infra", engine="codex")
        await dispatcher.dispatch_cron(cron)
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    call = run_job.calls[0]
    assert call["chat_id"] == 200
    assert call["text"] == "Run daily check"
    assert call["context"].project == "infra"
    assert call["engine_override"] == "codex"


@pytest.mark.anyio
async def test_no_project_still_sets_trigger_source():
    """rc4 (#271): RunContext is always created so trigger_source flows through."""
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_webhook(_make_webhook(), "Plain")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.project is None
    assert ctx.trigger_source == "webhook:test-wh"


@pytest.mark.anyio
async def test_dispatch_cron_sets_trigger_source():
    """rc4 (#271): cron dispatches tag context with cron:<id>."""
    from untether.triggers.settings import CronConfig

    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = CronConfig(id="daily-review", schedule="0 9 * * *", prompt="hi")
        await dispatcher.dispatch_cron(cron)
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.trigger_source == "cron:daily-review"


@pytest.mark.anyio
async def test_dispatch_cron_passes_permission_mode_to_run_context():
    """#330: CronConfig.permission_mode must flow to RunContext.permission_mode."""
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = CronConfig(
            id="autonomous-weekly",
            schedule="0 9 * * 1",
            engine="claude",
            prompt="weekly report",
            permission_mode="auto",
        )
        await dispatcher.dispatch_cron(cron)
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.permission_mode == "auto"
    assert ctx.trigger_source == "cron:autonomous-weekly"


@pytest.mark.anyio
async def test_dispatch_cron_omits_permission_mode_when_unset():
    """Crons without permission_mode leave the context field as None."""
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = CronConfig(id="plain", schedule="* * * * *", prompt="hello")
        await dispatcher.dispatch_cron(cron)
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.permission_mode is None


# ── #271 Tier 3: webhook dispatch records last_fired ───────────────────────


@pytest.mark.anyio
async def test_dispatch_webhook_records_last_fired(tmp_path):
    from untether.triggers import history

    history.reset_history()
    history.init_history(tmp_path / "untether.toml")
    try:
        transport = FakeTransport()
        run_job = RunJobCapture()

        async with anyio.create_task_group() as tg:
            dispatcher = TriggerDispatcher(
                run_job=run_job,
                transport=transport,
                default_chat_id=100,
                task_group=tg,
            )
            await dispatcher.dispatch_webhook(_make_webhook(id="gh"), "x")
            await anyio.sleep(0.01)
            tg.cancel_scope.cancel()

        assert history.get_last_fired("webhook", "gh") is not None
    finally:
        history.reset_history()


@pytest.mark.anyio
async def test_dispatch_webhook_history_failure_does_not_raise(monkeypatch, tmp_path):
    from untether.triggers import history

    history.reset_history()
    history.init_history(tmp_path / "untether.toml")
    try:

        def boom(self, kind: str, trigger_id: str) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(
            "untether.triggers.history.TriggerHistoryStore.record_fired", boom
        )

        transport = FakeTransport()
        run_job = RunJobCapture()

        async with anyio.create_task_group() as tg:
            dispatcher = TriggerDispatcher(
                run_job=run_job,
                transport=transport,
                default_chat_id=100,
                task_group=tg,
            )
            # Must not raise even though the history store does.
            await dispatcher.dispatch_webhook(_make_webhook(id="resilient"), "x")
            await anyio.sleep(0.01)
            tg.cancel_scope.cancel()

        # Run still queued.
        assert len(run_job.calls) == 1
    finally:
        history.reset_history()


@dataclass
class FlakyTransport(FakeTransport):
    """Transport whose first N sends fail (return None) before recovering.

    Models the #2535 class: a transient resolver blip at cron-fire time makes
    the Telegram announce send fail, which previously aborted the whole
    dispatch — the session was never spawned.
    """

    fail_first: int = 0
    attempts: int = 0

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef | None:
        self.attempts += 1
        if self.attempts <= self.fail_first:
            return None
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


@pytest.mark.anyio
async def test_cron_dispatch_retries_transient_send_failure(monkeypatch):
    """A transient announce-send failure is retried, and the job still runs."""
    from untether.triggers import dispatcher as dispatcher_mod

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0, 0.0))
    transport = FlakyTransport(fail_first=2)
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_cron(_make_cron())
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert transport.attempts == 3  # 1 initial + 2 retries
    assert len(run_job.calls) == 1  # the session is the payload — it spawned


@pytest.mark.anyio
async def test_cron_dispatch_aborts_after_retry_exhaustion(monkeypatch):
    """A persistent send outage still fails loudly after the bounded retries."""
    from untether.triggers import dispatcher as dispatcher_mod

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0, 0.0))
    transport = FlakyTransport(fail_first=99)
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_cron(_make_cron())
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert transport.attempts == 3  # bounded: 1 initial + len(SEND_RETRY_DELAYS)
    assert run_job.calls == []


@pytest.mark.anyio
async def test_743_dispatch_cron_passes_model_and_reasoning():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = CronConfig(
            id="cheap",
            schedule="0 9 * * 1",
            engine="claude",
            prompt="weekly report",
            model="sonnet",
            reasoning="low",
        )
        await dispatcher.dispatch_cron(cron)
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert (ctx.model, ctx.reasoning) == ("sonnet", "low")


@pytest.mark.anyio
async def test_743_dispatch_cron_omits_model_and_reasoning_when_unset():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_cron(
            CronConfig(id="plain", schedule="* * * * *", prompt="hello")
        )
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.model is None and ctx.reasoning is None


@pytest.mark.anyio
async def test_743_dispatch_webhook_has_no_model_override():
    transport = FakeTransport()
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_webhook(_make_webhook(), "Test prompt")
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    ctx = run_job.calls[0]["context"]
    assert ctx is not None
    assert ctx.model is None and ctx.reasoning is None


# ── #893: dispatch_cron reports whether the run was actually dispatched ──


@pytest.mark.anyio
async def test_893_dispatch_cron_returns_true_when_dispatched(monkeypatch):
    from untether.triggers import dispatcher as dispatcher_mod

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0, 0.0))
    transport = FlakyTransport(fail_first=1)
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job, transport=transport, default_chat_id=100, task_group=tg
        )
        result = await dispatcher.dispatch_cron(_make_cron())
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert result is True
    assert len(run_job.calls) == 1


@pytest.mark.anyio
async def test_893_dispatch_cron_returns_false_when_send_fails(monkeypatch):
    from untether.triggers import dispatcher as dispatcher_mod

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0, 0.0))
    transport = FlakyTransport(fail_first=99)
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job, transport=transport, default_chat_id=100, task_group=tg
        )
        result = await dispatcher.dispatch_cron(_make_cron())
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert result is False
    assert run_job.calls == []


@pytest.mark.anyio
async def test_893_dispatch_cron_retry_delays_override_is_single_attempt(
    monkeypatch,
):
    """``retry_delays=()`` makes exactly one send attempt (scheduler retry tick)."""
    from untether.triggers import dispatcher as dispatcher_mod

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0, 0.0))
    transport = FlakyTransport(fail_first=99)
    run_job = RunJobCapture()

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job, transport=transport, default_chat_id=100, task_group=tg
        )
        result = await dispatcher.dispatch_cron(_make_cron(), retry_delays=())
        tg.cancel_scope.cancel()

    assert result is False
    assert transport.attempts == 1


# ── #896: the daily budget refuses a trigger before it is announced ───────


@pytest.mark.anyio
async def test_896_refused_cron_is_not_announced_or_run() -> None:
    from untether.triggers.dispatcher import DISPATCH_REFUSED

    transport = FakeTransport()
    run_job = RunJobCapture()
    checks: list[tuple] = []

    async def budget_check(chat_id, context, engine_override) -> bool:
        checks.append((chat_id, context.trigger_source, engine_override))
        return True

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
            budget_check=budget_check,
        )
        result = await dispatcher.dispatch_cron(_make_cron(engine="claude"))
    assert result == DISPATCH_REFUSED
    assert run_job.calls == []
    assert transport.sent == []  # no "Scheduled" announcement
    assert checks == [(100, "cron:test-cron", "claude")]


@pytest.mark.anyio
async def test_896_refused_cron_skips_its_fetch(monkeypatch) -> None:
    """A refused cron's fetch step (an HTTP call or file read) never runs."""
    import untether.triggers.fetch as fetch_mod
    from untether.triggers.settings import CronFetchConfig

    fetched: list[str] = []

    async def budget_check(chat_id, context, engine_override) -> bool:
        return True

    async def _execute_fetch(cfg):
        fetched.append("x")
        return True, "", "data"

    monkeypatch.setattr(fetch_mod, "execute_fetch", _execute_fetch)
    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=RunJobCapture(),
            transport=FakeTransport(),
            default_chat_id=100,
            task_group=tg,
            budget_check=budget_check,
        )
        cron = _make_cron(
            fetch=CronFetchConfig(type="http_get", url="https://example.com")
        )
        await dispatcher.dispatch_cron(cron)
    assert fetched == []


@pytest.mark.anyio
async def test_896_open_budget_dispatches_normally() -> None:
    run_job = RunJobCapture()

    async def budget_check(chat_id, context, engine_override) -> bool:
        return False

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=FakeTransport(),
            default_chat_id=100,
            task_group=tg,
            budget_check=budget_check,
        )
        assert await dispatcher.dispatch_cron(_make_cron()) is True
    assert len(run_job.calls) == 1


@pytest.mark.anyio
async def test_896_refused_webhook_is_not_announced_or_run() -> None:
    transport = FakeTransport()
    run_job = RunJobCapture()

    async def budget_check(chat_id, context, engine_override) -> bool:
        return True

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
            budget_check=budget_check,
        )
        await dispatcher.dispatch_webhook(_make_webhook(), "Test prompt")
    assert run_job.calls == []
    assert transport.sent == []


@pytest.mark.anyio
async def test_896_budget_check_failure_fails_open() -> None:
    """A broken check must not stop triggers (``_run_engine`` still gates)."""
    run_job = RunJobCapture()

    async def budget_check(chat_id, context, engine_override) -> bool:
        raise RuntimeError("boom")

    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=FakeTransport(),
            default_chat_id=100,
            task_group=tg,
            budget_check=budget_check,
        )
        assert await dispatcher.dispatch_cron(_make_cron()) is True
    assert len(run_job.calls) == 1


@pytest.mark.anyio
async def test_906_undelivered_fetch_failure_notice_is_logged(monkeypatch) -> None:
    """#906: the fetch-failure notice send used to be fire-and-forget — when
    it failed, the cron aborted with nothing in the chat and nothing in the
    logs to say the user was never told."""
    import structlog

    import untether.triggers.fetch as fetch_mod
    from untether.triggers.settings import CronFetchConfig

    async def _execute_fetch(cfg):
        return False, "boom", None

    monkeypatch.setattr(fetch_mod, "execute_fetch", _execute_fetch)
    transport = FlakyTransport(fail_first=99)
    run_job = RunJobCapture()
    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=run_job,
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = _make_cron(
            fetch=CronFetchConfig(
                type="http_get", url="https://example.com", on_failure="abort"
            )
        )
        with structlog.testing.capture_logs() as logs:
            await dispatcher.dispatch_cron(cron)

    assert run_job.calls == []
    assert transport.attempts == 1
    undelivered = [
        e for e in logs if e["event"] == "triggers.cron.fetch_failed_notice_undelivered"
    ]
    assert len(undelivered) == 1
    assert undelivered[0]["log_level"] == "error"
    assert undelivered[0]["cron_id"] == "test-cron"
    assert undelivered[0]["chat_id"] == 100


# ── #1120: every fire gets its own run id, logged with its trigger ──


@pytest.mark.anyio
async def test_1120_each_fire_gets_a_distinct_run_id():
    from structlog.testing import capture_logs

    transport = FakeTransport()
    run_job = RunJobCapture()

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            dispatcher = TriggerDispatcher(
                run_job=run_job,
                transport=transport,
                default_chat_id=100,
                task_group=tg,
            )
            await dispatcher.dispatch_cron(_make_cron())
            await dispatcher.dispatch_cron(_make_cron())
            await dispatcher.dispatch_webhook(_make_webhook(), "p")
            await anyio.sleep(0.01)
            tg.cancel_scope.cancel()

    run_ids = [call["context"].run_id for call in run_job.calls]
    assert len(run_ids) == 3 and all(run_ids)
    assert len(set(run_ids)) == 3
    starting = [r for r in logs if r["event"] == "triggers.dispatch.starting"]
    assert [(r["trigger"], r["run_id"]) for r in starting] == [
        ("cron:test-cron", run_ids[0]),
        ("cron:test-cron", run_ids[1]),
        ("webhook:test-wh", run_ids[2]),
    ]


# ── #1123: a webhook whose announce never landed isn't recorded as fired ──


@pytest.mark.anyio
async def test_1123_failed_webhook_announce_is_not_recorded(monkeypatch, tmp_path):
    from untether.triggers import dispatcher as dispatcher_mod
    from untether.triggers import history

    monkeypatch.setattr(dispatcher_mod, "SEND_RETRY_DELAYS", (0.0,))
    history.reset_history()
    history.init_history(tmp_path / "untether.toml")
    try:
        run_job = RunJobCapture()
        async with anyio.create_task_group() as tg:
            dispatcher = TriggerDispatcher(
                run_job=run_job,
                transport=FlakyTransport(fail_first=99),
                default_chat_id=100,
                task_group=tg,
            )
            await dispatcher.dispatch_webhook(_make_webhook(id="gone"), "x")
            await anyio.sleep(0.01)
            tg.cancel_scope.cancel()

        assert run_job.calls == []
        assert history.get_last_fired("webhook", "gone") is None
    finally:
        history.reset_history()


# ── #1549: domain-shaped trigger ids go out as code, never as links ──

_DOMAIN_ID = "incident-example.com"


def _code_covers(sent: dict[str, Any], token: str) -> bool:
    text = sent["text"]
    at = len(text[: text.index(token)].encode("utf-16-le")) // 2
    length = len(token.encode("utf-16-le")) // 2
    return {"type": "code", "offset": at, "length": length} in (sent["entities"] or [])


@pytest.mark.anyio
async def test_1549_webhook_announce_sends_the_id_as_code():
    transport = FakeTransport()
    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=RunJobCapture(),
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        await dispatcher.dispatch_webhook(_make_webhook(id=_DOMAIN_ID), "x")
        await dispatcher.dispatch_cron(_make_cron(id=_DOMAIN_ID))
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()
    webhook_label, cron_label = transport.sent[0], transport.sent[1]
    assert "`" not in webhook_label["text"]  # plain text, no literal backticks
    assert _code_covers(webhook_label, f"webhook:{_DOMAIN_ID}")
    assert _code_covers(cron_label, f"cron:{_DOMAIN_ID}")


@pytest.mark.anyio
async def test_1549_action_notice_sends_the_id_as_code():
    transport = FakeTransport()
    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=RunJobCapture(),
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        hook = _make_webhook(
            id=_DOMAIN_ID,
            action="http_forward",
            prompt_template=None,
            forward_url="https://example.invalid/x",
            notify_on_failure=True,
        )
        from unittest.mock import AsyncMock, patch

        with patch(
            "untether.triggers.actions.execute_http_forward",
            new=AsyncMock(return_value=(False, "http_forward failed: 500")),
        ):
            await dispatcher.dispatch_action(hook, {}, b"{}")
        tg.cancel_scope.cancel()
    (notice,) = transport.sent
    assert "`" not in notice["text"]
    assert _code_covers(notice, f"webhook:{_DOMAIN_ID}")


@pytest.mark.anyio
async def test_1549_cron_fetch_failure_notice_sends_the_id_as_code():
    from unittest.mock import AsyncMock, patch

    transport = FakeTransport()
    async with anyio.create_task_group() as tg:
        dispatcher = TriggerDispatcher(
            run_job=RunJobCapture(),
            transport=transport,
            default_chat_id=100,
            task_group=tg,
        )
        cron = _make_cron(
            id=_DOMAIN_ID,
            prompt=None,
            prompt_template="{{data}}",
            fetch={"type": "http_get", "url": "https://example.invalid/x"},
        )
        with patch(
            "untether.triggers.fetch.execute_fetch",
            new=AsyncMock(return_value=(False, "fetch failed: HTTP 500", None)),
        ):
            await dispatcher.dispatch_cron(cron)
        tg.cancel_scope.cancel()
    notice = transport.sent[0]
    assert "fetch failed" in notice["text"]
    assert _code_covers(notice, f"cron:{_DOMAIN_ID}")
