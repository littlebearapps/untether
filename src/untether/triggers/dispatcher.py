"""Dispatch trigger events into the Untether run pipeline."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Any, Final, Literal
from uuid import uuid4

import anyio
from anyio.abc import TaskGroup

from ..context import RunContext
from ..logging import get_logger
from ..transport import RenderedMessage, SendOptions, Transport
from . import caps, journal
from .settings import CronConfig, WebhookConfig

logger = get_logger(__name__)

# Type alias matching the run_job() closure signature in loop.py.
RunJobFn = Callable[..., Awaitable[None]]

# #1568: ``(trigger_source, max_runs_per_day, timezone)``: tell the admin DMs
# that a trigger reached its daily cap.
CapNoticeFn = Callable[[str, int, str | None], Coroutine[Any, Any, None]]

# #896: ``(chat_id, context, engine_override) -> refused``. True means the
# daily cost budget's "Stop at limit" refuses the run and the chat has been
# told (once a day per trigger); nothing is announced or started.
BudgetCheckFn = Callable[[int, RunContext, str | None], Awaitable[bool]]

# #896: ``dispatch_cron`` result when the daily budget refused the run.
DISPATCH_REFUSED: Final = "refused"
type DispatchResult = bool | Literal["refused"]

# Bounded retry schedule (seconds) for the trigger announce send. A transient
# resolver/network blip at cron-fire time must not cost the whole dispatch —
# the session is the payload, the announce is decoration. One DNS hiccup in the
# 06:45 second silently killed a whole scheduled run (auditor-toolkit#2535);
# two retries ride out a blip while a real outage still fails loudly within
# ~35s of the trigger firing.
SEND_RETRY_DELAYS: tuple[float, ...] = (5.0, 30.0)

# #1220: ``_fetch_and_render`` result for an empty fetch with ``skip_if_empty``.
_SKIPPED_EMPTY: Final = object()


def _label_message(text: str, token: str | None) -> RenderedMessage:
    """#1549: a plain-text trigger message with its ``webhook:<id>`` /
    ``cron:<id>`` token as a code entity. Telegram auto-links domain-shaped
    text in a plain message, so an id like ``incident-example.com`` became a
    link to a domain nobody owns; a code span never is."""
    if not token or token not in text:
        return RenderedMessage(text=text)
    at = text.index(token)
    entity = {
        "type": "code",
        "offset": len(text[:at].encode("utf-16-le")) // 2,
        "length": len(token.encode("utf-16-le")) // 2,
    }
    return RenderedMessage(text=text, extra={"entities": [entity]})


def fetch_is_empty(data: Any) -> bool:
    """#1220: blank text, ``[]``, ``{}`` or nothing (an HTTP 204 body)."""
    if data is None:
        return True
    if isinstance(data, str):
        return not data.strip()
    return isinstance(data, (list, dict)) and not data


def build_run_context(
    trigger: CronConfig | WebhookConfig, *, strict: bool = False
) -> RunContext:
    """The one ``RunContext`` builder for crons and webhooks (#1122).

    Every ``TriggerRunOptions`` field is forwarded the same way for both, so
    a webhook gets exactly the run options a cron does. ``strict`` marks a
    webhook fired under ``webhook_defaults = "strict"`` (#1118).
    """
    kind = "webhook" if isinstance(trigger, WebhookConfig) else "cron"
    return RunContext(
        project=trigger.project,
        # rc4 (#271): always set, so the meta footer can render provenance
        # even when no project is configured.
        trigger_source=f"{kind}:{trigger.id}",
        run_id=str(uuid4()),  # #1120
        permission_mode=trigger.permission_mode,
        model=trigger.model,
        reasoning=trigger.reasoning,
        allowed_tools=(
            tuple(trigger.allowed_tools) if trigger.allowed_tools is not None else None
        ),
        strict_webhook=strict and kind == "webhook",
        env=tuple(sorted((trigger.env or {}).items())),  # #1121
        agent=trigger.agent,
        max_turns=trigger.max_turns,  # #1125
        max_budget_usd=trigger.max_budget_usd,
        max_elapsed_s=trigger.max_elapsed_s,
        quiet_sentinel=trigger.effective_quiet_sentinel(),  # #1220
    )


@dataclass(slots=True)
class TriggerDispatcher:
    """Bridge between trigger sources (webhooks/crons) and ``run_job()``."""

    run_job: RunJobFn
    transport: Transport
    default_chat_id: int
    task_group: TaskGroup
    budget_check: BudgetCheckFn | None = None
    cap_notice: CapNoticeFn | None = None

    def skip(
        self,
        trigger: CronConfig | WebhookConfig,
        gate: caps.Gate,
        default_timezone: str | None,
    ) -> None:
        """#1568: record a fire that ``caps.gate`` stopped, and send the day's
        one cap notice. Nothing is posted to the trigger's chat."""
        context = build_run_context(trigger)
        logger.info(
            "triggers.run_skipped",
            trigger=context.trigger_source,
            outcome=gate.outcome,
            deferred=gate.outcome == "quiet_hours"
            and trigger.quiet_hours_mode == "defer",
            notice_sent=gate.notify,
        )
        journal.record_run(
            context,
            outcome=gate.outcome,
            ok=gate.outcome == "quiet_hours",
            engine=trigger.engine,
        )
        if gate.notify and self.cap_notice is not None:
            self.task_group.start_soon(
                self.cap_notice,
                context.trigger_source,
                trigger.max_runs_per_day,
                trigger.timezone or default_timezone,
            )

    async def _run_counted(self, slot: caps.RunSlot, *args: Any) -> None:
        """#1568: ``run_job`` for a run with a slot. It can still end before
        any engine starts (a restart drain, the daily budget, an unavailable
        engine or project folder, a RAM or concurrency guard, /cancel while on
        hold, an error); the slot is then handed back."""
        launched = False

        def on_spawn(spawned: bool) -> None:
            nonlocal launched
            launched = spawned
            if not spawned:
                # A guard or /cancel decided; only a drain leaves it owed.
                slot.owed = False

        cancelled = False
        try:
            await self.run_job(*args, on_spawn=on_spawn)
        except anyio.get_cancelled_exc_class():
            cancelled = True
            raise
        finally:
            if not launched:
                caps.refund(slot, cancelled=cancelled, by_run=True)

    async def _budget_refused(
        self, chat_id: int, context: RunContext, engine_override: str | None
    ) -> bool:
        """#896: ask the daily budget gate before announcing a run. Fails
        open — ``_run_engine`` still gates every run that starts."""
        if self.budget_check is None:
            return False
        try:
            return await self.budget_check(chat_id, context, engine_override)
        except Exception:  # noqa: BLE001 — a broken check must not stop triggers
            logger.warning(
                "triggers.dispatch.budget_check_failed",
                trigger=context.trigger_source,
                exc_info=True,
            )
            return False

    async def dispatch_webhook(
        self,
        webhook: WebhookConfig,
        prompt: str,
        *,
        strict: bool = False,
        slot: caps.RunSlot | None = None,
    ) -> None:
        """``strict``: ``[triggers] webhook_defaults = "strict"`` (#1118).
        ``slot`` (#1568): the caller refunds it unless ``run_job`` was started."""
        chat_id = webhook.chat_id or self.default_chat_id
        context = build_run_context(webhook, strict=strict)
        engine_override = webhook.engine
        label = f"\N{HIGH VOLTAGE SIGN} Trigger: webhook:{webhook.id}"

        if await self._budget_refused(chat_id, context, engine_override):
            # #896: nothing ran, so nothing is recorded as fired
            journal.record_run(
                context, outcome="refused", ok=False, engine=engine_override
            )
            return
        if not await self._dispatch(
            chat_id, label, prompt, context, engine_override, slot=slot
        ):
            # #1123: the announce never landed, so nothing ran; recording it
            # would show a phantom "last fired" on the /config:tg page.
            return
        # #271 Tier 3: record last-fired-at for the /config:tg page.
        from . import history

        history.record_fired("webhook", webhook.id)

    async def dispatch_cron(
        self,
        cron: CronConfig,
        *,
        retry_delays: tuple[float, ...] | None = None,
        slot: caps.RunSlot | None = None,
    ) -> DispatchResult:
        """Dispatch *cron*; return ``False`` only when nothing ran.

        ``False`` means the announce send failed after its retries, so no run
        was started and the caller may safely try again (#893: a ``run_once``
        cron stays pending instead of being consumed).
        :data:`DISPATCH_REFUSED` means the daily cost budget refused it
        before anything was announced or fetched (#896) — nothing ran, and
        retrying before midnight is pointless. Every other outcome — a
        started run, or a fetch ``on_failure = "abort"`` that the user was
        notified about — returns ``True``. ``retry_delays`` overrides
        :data:`SEND_RETRY_DELAYS` (the scheduler's retry ticks pass ``()``).
        ``slot`` (#1568): the caller refunds it unless ``run_job`` was started.
        """
        chat_id = cron.chat_id or self.default_chat_id
        context = build_run_context(cron)
        engine_override = cron.engine
        label = f"\N{ALARM CLOCK} Scheduled: cron:{cron.id}"

        if await self._budget_refused(chat_id, context, engine_override):
            journal.record_run(
                context, outcome="refused", ok=False, engine=engine_override
            )
            return DISPATCH_REFUSED

        # If cron has a fetch step, execute it before rendering the prompt.
        if cron.fetch is not None:
            prompt = await self._fetch_and_render(cron)
            if prompt is _SKIPPED_EMPTY:
                # #1220: nothing to look at — no announce, no run. Counts as
                # fired (a run_once cron is consumed).
                journal.record_run(
                    context, outcome="skipped_empty", ok=True, engine=engine_override
                )
                return True
            if prompt is None:
                # fetch failed with on_failure=abort (handled)
                journal.record_run(
                    context, outcome="fetch_aborted", ok=False, engine=engine_override
                )
                return True
        elif cron.prompt_template:
            # prompt_template without fetch — render with empty payload.
            from .templating import render_template_fields

            prompt = render_template_fields(cron.prompt_template, {})
        else:
            prompt = cron.prompt or ""

        return await self._dispatch(
            chat_id,
            label,
            prompt,
            context,
            engine_override,
            retry_delays=retry_delays,
            slot=slot,
        )

    async def _fetch_and_render(self, cron: CronConfig) -> Any:
        """Execute cron fetch step and build the prompt.

        Returns the rendered prompt, ``None`` if fetch failed and
        ``on_failure`` is ``"abort"``, or ``_SKIPPED_EMPTY`` (#1220).
        """
        from .fetch import build_fetch_prompt, execute_fetch

        assert cron.fetch is not None
        chat_id = cron.chat_id or self.default_chat_id

        ok, error_msg, data = await execute_fetch(cron.fetch)

        if not ok:
            logger.warning(
                "triggers.cron.fetch_failed",
                cron_id=cron.id,
                error=error_msg,
            )
            if cron.fetch.on_failure == "abort":
                # Notify user of the failure.
                # #1439: the next step, not just the failure.
                fail_label = (
                    f"\u274c cron:{cron.id} fetch failed: {error_msg}\n"
                    "Check the cron's fetch settings in untether.toml; it"
                    " runs again at its next scheduled time."
                )
                sent = await self.transport.send(
                    channel_id=chat_id,
                    message=_label_message(fail_label, f"cron:{cron.id}"),
                    options=SendOptions(notify=True),
                )
                if sent is None:
                    # #906: the cron is aborting and the chat was not told.
                    logger.error(
                        "triggers.cron.fetch_failed_notice_undelivered",
                        cron_id=cron.id,
                        chat_id=chat_id,
                    )
                return None
            # on_failure=run_with_error — inject error into prompt.
            data = f"[FETCH ERROR: {error_msg}]"
        elif cron.fetch.skip_if_empty and fetch_is_empty(data):
            logger.debug("triggers.cron.fetch_empty_skip", cron_id=cron.id)
            return _SKIPPED_EMPTY

        return build_fetch_prompt(
            cron.prompt,
            cron.prompt_template,
            data,
            cron.fetch.store_as,
        )

    async def _dispatch(
        self,
        chat_id: int,
        label: str,
        prompt: str,
        context: RunContext | None,
        engine_override: str | None,
        *,
        retry_delays: tuple[float, ...] | None = None,
        slot: caps.RunSlot | None = None,
    ) -> bool:
        """Announce and start the run; ``False`` if the announce never landed.

        ``False`` is returned only before ``run_job`` is scheduled, so a caller
        retrying on ``False`` can never double-dispatch (#893).
        """
        # Send a notification message so run_job has a message_id to reply to.
        # Retried on failure per SEND_RETRY_DELAYS before giving up.
        delays = SEND_RETRY_DELAYS if retry_delays is None else retry_delays
        notify_ref = await self.transport.send(
            channel_id=chat_id,
            message=_label_message(label, context.trigger_source if context else None),
            options=SendOptions(notify=False),
        )
        for delay in delays:
            if notify_ref is not None:
                break
            logger.warning("triggers.dispatch.send_retry", label=label, retry_in=delay)
            await anyio.sleep(delay)
            notify_ref = await self.transport.send(
                channel_id=chat_id,
                message=_label_message(
                    label, context.trigger_source if context else None
                ),
                options=SendOptions(notify=False),
            )
        if notify_ref is None:
            logger.error("triggers.dispatch.send_failed", label=label, chat_id=chat_id)
            # #1123: a run_once cron retrying this writes one line per attempt.
            journal.record_run(
                context, outcome="announce_failed", ok=False, engine=engine_override
            )
            return False

        logger.info(
            "triggers.dispatch.starting",
            label=label,
            chat_id=chat_id,
            project=context.project if context else None,
            trigger=context.trigger_source if context else None,
            run_id=context.run_id if context else None,
            engine=engine_override,
        )

        run_job = self.run_job
        if slot is not None:
            run_job = partial(self._run_counted, slot)
        self.task_group.start_soon(
            run_job,
            chat_id,
            notify_ref.message_id,
            prompt,
            None,  # resume_token
            context,
            None,  # thread_id
            None,  # chat_session_key
            None,  # reply_ref
            None,  # on_thread_known
            engine_override,
            None,  # progress_ref
        )
        if slot is not None:
            slot.handed_over = True  # ``_run_counted`` refunds it from here
        return True

    async def dispatch_action(
        self,
        webhook: WebhookConfig,
        payload: dict[str, Any],
        raw_body: bytes,
        saved_path: str | None = None,
    ) -> None:
        """Execute a non-agent webhook action (file_write, http_forward, notify_only).

        *saved_path* is the server-set path of a multipart upload (#1584).
        """
        from .actions import (
            execute_file_write,
            execute_http_forward,
            execute_notify_message,
        )

        chat_id = webhook.chat_id or self.default_chat_id
        action = webhook.action

        logger.info(
            "triggers.action.start",
            webhook_id=webhook.id,
            action=action,
        )

        if action == "file_write":
            ok, msg = await execute_file_write(
                webhook, payload, raw_body, saved_path=saved_path
            )
        elif action == "http_forward":
            ok, msg = await execute_http_forward(webhook, payload, raw_body)
        elif action == "notify_only":
            msg = execute_notify_message(webhook, payload)
            ok = True
        else:
            logger.error(
                "triggers.action.unknown", action=action, webhook_id=webhook.id
            )
            return

        # Send notification to Telegram if configured.
        should_notify = (ok and webhook.notify_on_success) or (
            not ok and webhook.notify_on_failure
        )

        if action == "notify_only":
            # notify_only always sends the message.
            await self.transport.send(
                channel_id=chat_id,
                message=RenderedMessage(text=msg),
                options=SendOptions(notify=True),
            )
        elif should_notify:
            icon = "\u2705" if ok else "\u274c"
            label = f"{icon} webhook:{webhook.id} ({action}): {msg}"
            if not ok:
                # #1439: a failed action names where to fix it.
                label += "\nCheck this webhook's action settings in untether.toml."
            await self.transport.send(
                channel_id=chat_id,
                message=_label_message(label, f"webhook:{webhook.id}"),
                options=SendOptions(notify=not ok),
            )

        logger.info(
            "triggers.action.done",
            webhook_id=webhook.id,
            action=action,
            ok=ok,
            message=msg,
        )
        # #271 Tier 3: record last-fired-at for non-agent actions too — the
        # webhook still fired even if it didn't spawn a run.
        from . import history

        history.record_fired("webhook", webhook.id)
