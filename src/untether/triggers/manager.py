"""Mutable holder for trigger configuration, supporting hot-reload.

The ``TriggerManager`` is shared between the cron scheduler and webhook
server.  On config reload, the manager's state is atomically replaced
so that subsequent ticks/requests see the new configuration immediately.
"""

from __future__ import annotations

import datetime
from collections.abc import Collection
from pathlib import Path

from ..logging import get_logger
from .run_once_state import (
    iso_now,
    load_fired_state,
    load_pending_state,
    resolve_pending_path,
    resolve_state_path,
    save_fired_state,
    save_pending_state,
)
from .settings import CronConfig, TriggersSettings, WebhookConfig

logger = get_logger(__name__)

__all__ = ["TriggerManager"]


class TriggerManager:
    """Thread-safe (single-event-loop) mutable trigger configuration holder.

    The cron scheduler reads ``crons`` and ``default_timezone`` each tick.
    The webhook server calls ``webhook_for_path()`` on each request.
    ``update()`` replaces both atomically via simple attribute assignment —
    safe in a single-threaded asyncio loop because coroutines only yield
    at ``await`` points.
    """

    __slots__ = (
        "_bound_server",
        "_crons",
        "_default_timezone",
        "_exposed",
        "_fired_run_once",
        "_paused",
        "_pending_run_once",
        "_refused_webhook_ids",
        "_run_once_pending_path",
        "_run_once_state_path",
        "_trusted_proxy_header",
        "_webhook_defaults",
        "_webhooks_by_path",
    )

    def __init__(
        self,
        settings: TriggersSettings | None = None,
        *,
        config_path: Path | None = None,
        keep_fired: Collection[str] = (),
    ) -> None:
        self._crons: list[CronConfig] = []
        # #1585: the webhook listener binds once, from the first settings;
        # a reload can't move it, so the refusal check must keep seeing them.
        self._bound_server: TriggersSettings | None = None
        self._exposed: bool = False
        self._webhooks_by_path: dict[str, WebhookConfig] = {}
        # #1146: auth="none" webhooks the last update() refused, so a reload
        # can announce them in Telegram (not just the log).
        self._refused_webhook_ids: tuple[str, ...] = ()
        self._default_timezone: str | None = None
        # #1118: `[triggers] webhook_defaults`, read by the server per request.
        self._webhook_defaults: str = "compat"
        # #1119: the proxy header the webhook server trusts (exposed only).
        self._trusted_proxy_header: str | None = None
        # #294: master pause flag — in-memory only (no persistence). Triggers
        # auto-resume on restart, which is the safe default. Set via
        # pause()/resume(); read by the cron scheduler each tick and by the
        # webhook server on each request.
        self._paused: bool = False
        # #317: persistent fired-state for ``run_once`` crons so restarts
        # and config hot-reloads don't re-fire already-completed one-shots.
        # ``config_path=None`` keeps the old in-memory-only behaviour (used
        # by the large existing test suite where persistence is irrelevant).
        self._run_once_state_path: Path | None = (
            resolve_state_path(config_path) if config_path is not None else None
        )
        self._fired_run_once: dict[str, str] = (
            load_fired_state(self._run_once_state_path)
            if self._run_once_state_path is not None
            else {}
        )
        # #893: run_once crons whose announce send failed → UTC time of the
        # first failed fire, persisted so a restart inside the retry window
        # resumes the retries (or gives the one-shot up once it has passed).
        self._run_once_pending_path: Path | None = (
            resolve_pending_path(config_path) if config_path is not None else None
        )
        self._pending_run_once: dict[str, datetime.datetime] = (
            _parse_pending(load_pending_state(self._run_once_pending_path))
            if self._run_once_pending_path is not None
            else {}
        )
        if settings is not None:
            self.update(settings, keep_fired=keep_fired)

    def update(
        self, settings: TriggersSettings, *, keep_fired: Collection[str] = ()
    ) -> None:
        """Replace cron and webhook configuration.

        Creates new container objects so that in-flight iterations over
        the previous ``crons`` list are unaffected.

        ``keep_fired`` (#1279): cron ids still written in the TOML but not in
        ``settings.crons`` (a skipped entry, or the whole block disabled);
        their run_once fired state survives instead of being pruned.
        """
        old_cron_ids = {c.id for c in self._crons}
        old_webhook_ids = {wh.id for wh in self._webhooks_by_path.values()}

        # #317: filter out crons whose id is in the fired-once set so
        # reloads don't re-activate one-shots.
        incoming_cron_ids = {c.id for c in settings.crons}
        self._crons = [c for c in settings.crons if c.id not in self._fired_run_once]
        # Clean fired-state entries for crons that are no longer in the
        # TOML at all — lets the user re-add the same id later under a
        # fresh schedule.
        stale_fired = set(self._fired_run_once) - incoming_cron_ids - set(keep_fired)
        if stale_fired:
            for cron_id in stale_fired:
                self._fired_run_once.pop(cron_id, None)
            self._persist_fired_state()
            logger.info(
                "triggers.cron.run_once_state_cleaned",
                dropped=sorted(stale_fired),
            )
        # #893: a pending retry only outlives a reload while its one-shot is
        # still active (removed from the TOML or already fired → forget it).
        active_ids = {c.id for c in self._crons}
        stale_pending = set(self._pending_run_once) - active_ids
        if stale_pending:
            for cron_id in stale_pending:
                del self._pending_run_once[cron_id]
            self._persist_pending_state()

        # #382: on a non-loopback bind — or, #1119, on any bind marked
        # ``[triggers.server] exposed`` — drop auth="none" webhooks so a
        # reload can't open an unauthenticated remote-agent-run hole on the
        # live server (mirrors the initial-bind guard in
        # server.run_webhook_server). Lazy import to avoid the server<->manager
        # import cycle.
        from .server import (
            _unauthenticated_on_public_bind,
            trusted_proxy_header_in_effect,
            unauthenticated_refusal_hint,
        )

        if self._bound_server is None:
            self._bound_server = settings
        # #1585: refuse when either the live listener or the new setting is
        # public (host or ``exposed`` edits only apply after a restart).
        bound = settings.model_copy(update={"server": self._bound_server.server})
        refused_unauth = set(_unauthenticated_on_public_bind(settings)) | set(
            _unauthenticated_on_public_bind(bound)
        )
        self._exposed = settings.server.exposed or bound.server.exposed
        self._refused_webhook_ids = tuple(sorted(refused_unauth))
        self._trusted_proxy_header = trusted_proxy_header_in_effect(settings)

        self._webhooks_by_path = {
            wh.path: wh for wh in settings.webhooks if wh.id not in refused_unauth
        }
        self._default_timezone = settings.default_timezone
        self._webhook_defaults = settings.webhook_defaults

        new_cron_ids = {c.id for c in self._crons}
        new_webhook_ids = {wh.id for wh in self._webhooks_by_path.values()}

        # Log changes for observability.
        added_crons = new_cron_ids - old_cron_ids
        removed_crons = old_cron_ids - new_cron_ids
        added_webhooks = new_webhook_ids - old_webhook_ids
        removed_webhooks = old_webhook_ids - new_webhook_ids

        if added_crons or removed_crons or added_webhooks or removed_webhooks:
            logger.info(
                "triggers.manager.updated",
                crons_added=sorted(added_crons) if added_crons else None,
                crons_removed=sorted(removed_crons) if removed_crons else None,
                webhooks_added=sorted(added_webhooks) if added_webhooks else None,
                webhooks_removed=sorted(removed_webhooks) if removed_webhooks else None,
                total_crons=len(self._crons),
                total_webhooks=len(self._webhooks_by_path),
            )

        # #382: loudly refuse unauthenticated webhooks dropped on a public bind.
        if refused_unauth:
            if self._exposed:
                hint_settings = bound if bound.server.exposed else settings
            else:
                public_now = _unauthenticated_on_public_bind(settings)
                hint_settings = settings if public_now else bound
            logger.error(
                "triggers.server.refused_unauthenticated",
                host=settings.server.host,
                exposed=self._exposed,
                webhook_ids=sorted(refused_unauth),
                hint=unauthenticated_refusal_hint(hint_settings),
            )
        if settings.enabled and (
            settings.server.host,
            settings.server.port,
            settings.server.exposed,
        ) != (
            self._bound_server.server.host,
            self._bound_server.server.port,
            self._bound_server.server.exposed,
        ):
            logger.warning(
                "config.reload.restart_required",
                key="triggers.server",
                hint=(
                    "The webhook server keeps its startup host, port and exposed "
                    "setting until Untether restarts."
                ),
            )

        # #1119: the header is only trusted on an exposed server; say so
        # rather than silently ignoring it.
        if settings.server.trusted_proxy_header and not settings.server.exposed:
            logger.warning(
                "triggers.server.trusted_proxy_header_ignored",
                header=settings.server.trusted_proxy_header,
                hint=(
                    "trusted_proxy_header is only honoured with "
                    "[triggers.server] exposed = true."
                ),
            )

        # Warn about the unauthenticated webhooks we DID register (loopback or
        # explicit opt-in).
        for wh in settings.webhooks:
            if (
                wh.auth == "none"
                and wh.id in added_webhooks
                and wh.id not in refused_unauth
            ):
                logger.warning(
                    "triggers.webhook.no_auth",
                    webhook_id=wh.id,
                    path=wh.path,
                )

    def disable(self) -> None:
        """Drop every cron and webhook (``[triggers]`` turned off or removed),
        keeping run_once fired state so turning triggers back on can't re-arm
        a completed one-shot (#1279)."""
        self.update(TriggersSettings(), keep_fired=self._fired_run_once)

    @property
    def crons(self) -> list[CronConfig]:
        """Current cron list — the scheduler iterates this each tick."""
        return self._crons

    @property
    def default_timezone(self) -> str | None:
        return self._default_timezone

    @property
    def exposed(self) -> bool:
        """#1585: ``exposed`` holds on the live server or in the config."""
        return self._exposed

    @property
    def strict_webhooks(self) -> bool:
        """#1118: ``[triggers] webhook_defaults = "strict"`` is in effect."""
        return self._webhook_defaults == "strict"

    def webhook_for_path(self, path: str) -> WebhookConfig | None:
        """Look up a webhook by its HTTP path."""
        return self._webhooks_by_path.get(path)

    @property
    def trusted_proxy_header(self) -> str | None:
        """#1119: header holding the real client address, or None (only set
        when ``[triggers.server] exposed`` is on)."""
        return self._trusted_proxy_header

    @property
    def refused_webhook_ids(self) -> tuple[str, ...]:
        """#1146: ids of the ``auth="none"`` webhooks the last update refused
        (``[triggers.server] exposed`` or a non-loopback host), sorted."""
        return self._refused_webhook_ids

    @property
    def webhook_count(self) -> int:
        return len(self._webhooks_by_path)

    def cron_ids(self) -> list[str]:
        """Return a snapshot list of all configured cron ids."""
        return [c.id for c in self._crons]

    def webhook_ids(self) -> list[str]:
        """Return a snapshot list of all configured webhook ids."""
        return [wh.id for wh in self._webhooks_by_path.values()]

    def secret_webhook_ids(self) -> list[str]:
        """Ids of the live webhooks that accept a secret (bearer / HMAC) —
        what a failed reload leaves active with its old secret (#1117)."""
        return [wh.id for wh in self._webhooks_by_path.values() if wh.auth != "none"]

    def crons_for_chat(
        self, chat_id: int, default_chat_id: int | None = None
    ) -> list[CronConfig]:
        """Return crons that target the given chat.

        A cron with ``chat_id=None`` falls back to ``default_chat_id``; when
        ``default_chat_id`` is also ``None``, such crons are excluded.
        """
        return [
            c
            for c in self._crons
            if (c.chat_id if c.chat_id is not None else default_chat_id) == chat_id
        ]

    def webhooks_for_chat(
        self, chat_id: int, default_chat_id: int | None = None
    ) -> list[WebhookConfig]:
        """Return webhooks that target the given chat (same fallback as ``crons_for_chat``)."""
        return [
            wh
            for wh in self._webhooks_by_path.values()
            if (wh.chat_id if wh.chat_id is not None else default_chat_id) == chat_id
        ]

    def remove_cron(self, cron_id: str) -> bool:
        """Atomically remove a cron by id; returns ``True`` if found.

        Used by the ``run_once`` flag to disable a cron after its first fire.
        Replaces ``self._crons`` with a new list so that in-flight iterations
        see a consistent snapshot (same pattern as ``update()``).

        #317: also records ``cron_id`` in the persistent fired-state so the
        one-shot doesn't re-fire on the next config reload or restart.
        """
        if not self._consume_run_once(cron_id):
            return False
        logger.info(
            "triggers.cron.run_once_completed",
            cron_id=cron_id,
            remaining_crons=len(self._crons),
        )
        return True

    def abandon_run_once(self, cron_id: str, *, pending_since: str) -> bool:
        """Give up on a ``run_once`` cron that could never be dispatched (#893).

        Called by the scheduler once its retry window has elapsed after a
        failed announce send. The cron is consumed exactly like a completed
        one-shot (so it can't surprise-fire on a later schedule match, e.g.
        the same date next year) but logged at error level as
        ``triggers.cron.run_once_lost`` so the loss is never silent.
        """
        if not self._consume_run_once(cron_id):
            return False
        logger.error(
            "triggers.cron.run_once_lost",
            cron_id=cron_id,
            pending_since=pending_since,
            remaining_crons=len(self._crons),
            hint=(
                "The scheduled message could not be posted, so the one-shot "
                "never ran. Check the cron's chat_id, then give it a new id "
                "(or remove and re-add it) to schedule it again."
            ),
        )
        return True

    def _consume_run_once(self, cron_id: str) -> bool:
        """Drop *cron_id* from the active list and persist it as fired."""
        for i, c in enumerate(self._crons):
            if c.id == cron_id:
                self._crons = [*self._crons[:i], *self._crons[i + 1 :]]
                self._fired_run_once[cron_id] = iso_now()
                self._persist_fired_state()
                self.clear_run_once_pending(cron_id)
                return True
        return False

    def _persist_fired_state(self) -> None:
        """Write the fired-once set to disk if a state path is configured."""
        if self._run_once_state_path is not None:
            save_fired_state(self._run_once_state_path, self._fired_run_once)

    # ------------------------------------------------------------------ #
    # #893: run_once crons pending a retry after a failed announce send
    # ------------------------------------------------------------------ #

    def run_once_pending_since(self, cron_id: str) -> datetime.datetime | None:
        """UTC time of the first failed fire of a pending one-shot, else None."""
        return self._pending_run_once.get(cron_id)

    def mark_run_once_pending(self, cron_id: str, since: datetime.datetime) -> bool:
        """Record an active one-shot as pending a retry (persisted). False if
        it is already pending or no longer active (e.g. a reload removed it
        mid-dispatch)."""
        if cron_id in self._pending_run_once or cron_id not in {
            c.id for c in self._crons
        }:
            return False
        self._pending_run_once[cron_id] = since
        self._persist_pending_state()
        return True

    def clear_run_once_pending(self, cron_id: str) -> None:
        """Forget a pending retry (dispatched, given up or removed)."""
        if self._pending_run_once.pop(cron_id, None) is not None:
            self._persist_pending_state()

    def _persist_pending_state(self) -> None:
        if self._run_once_pending_path is not None:
            save_pending_state(
                self._run_once_pending_path,
                {k: v.isoformat() for k, v in self._pending_run_once.items()},
            )

    def fired_run_once_ids(self) -> list[str]:
        """Return a snapshot of cron ids that have already fired (#317)."""
        return sorted(self._fired_run_once)

    # ------------------------------------------------------------------ #
    # #294: master pause toggle
    # ------------------------------------------------------------------ #

    @property
    def is_paused(self) -> bool:
        """Whether the master trigger pause flag is set."""
        return self._paused

    def pause(self) -> bool:
        """Pause all trigger dispatch. Returns ``True`` if state changed."""
        if self._paused:
            return False
        self._paused = True
        logger.info(
            "triggers.manager.paused",
            crons=len(self._crons),
            webhooks=len(self._webhooks_by_path),
        )
        return True

    def resume(self) -> bool:
        """Resume trigger dispatch. Returns ``True`` if state changed."""
        if not self._paused:
            return False
        self._paused = False
        logger.info(
            "triggers.manager.resumed",
            crons=len(self._crons),
            webhooks=len(self._webhooks_by_path),
        )
        return True


def _parse_pending(raw: dict[str, str]) -> dict[str, datetime.datetime]:
    """#893: persisted ``{cron_id: iso}`` → aware UTC datetimes (bad entries
    are skipped; a naive timestamp is taken as UTC)."""
    pending: dict[str, datetime.datetime] = {}
    for cron_id, value in raw.items():
        try:
            since = datetime.datetime.fromisoformat(value)
        except ValueError:
            continue
        if since.tzinfo is None:
            since = since.replace(tzinfo=datetime.UTC)
        pending[cron_id] = since
    return pending
