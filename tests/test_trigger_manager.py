"""Tests for TriggerManager — mutable trigger config holder for hot-reload."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from untether.transport import MessageRef
from untether.triggers.manager import TriggerManager
from untether.triggers.server import build_webhook_app
from untether.triggers.settings import TriggersSettings, parse_trigger_config

# ── Helpers ──────────────────────────────────────────────────────────


def _settings(**overrides: Any) -> TriggersSettings:
    base: dict[str, Any] = {"enabled": True}
    base.update(overrides)
    return parse_trigger_config(base)


def _webhook(
    wh_id: str = "wh1",
    path: str = "/hooks/test",
    secret: str = "tok_123",
    **kw: Any,
) -> dict[str, Any]:
    return {
        "id": wh_id,
        "path": path,
        "auth": "bearer",
        "secret": secret,
        "prompt_template": "Event: {{text}}",
        **kw,
    }


def _cron(
    cron_id: str = "cr1",
    schedule: str = "0 9 * * *",
    prompt: str = "hello",
    **kw: Any,
) -> dict[str, Any]:
    return {"id": cron_id, "schedule": schedule, "prompt": prompt, **kw}


@dataclass
class FakeTransport:
    sent: list[dict[str, Any]] = field(default_factory=list)
    _next_id: int = 1

    async def send(self, *, channel_id, message, options=None):
        ref = MessageRef(channel_id=channel_id, message_id=self._next_id)
        self._next_id += 1
        self.sent.append({"channel_id": channel_id, "text": message.text})
        return ref

    async def edit(self, *, ref, message, wait=True):
        return ref

    async def delete(self, *, ref):
        return True

    async def close(self):
        pass


@dataclass
class FakeTaskGroup:
    tasks: list = field(default_factory=list)

    def start_soon(self, fn, *args):
        self.tasks.append((fn, args))


@dataclass
class RunJobCapture:
    calls: list = field(default_factory=list)

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)


def _make_dispatcher(transport=None, run_job=None):
    from untether.triggers.dispatcher import TriggerDispatcher

    transport = transport or FakeTransport()
    run_job = run_job or RunJobCapture()
    return TriggerDispatcher(
        run_job=run_job,
        transport=transport,
        default_chat_id=100,
        task_group=FakeTaskGroup(),  # type: ignore[arg-type]
    )


# ── TriggerManager unit tests ───────────────────────────────────────


class TestTriggerManagerInit:
    def test_empty_init(self):
        mgr = TriggerManager()
        assert mgr.crons == []
        assert mgr.webhook_for_path("/any") is None
        assert mgr.webhook_count == 0
        assert mgr.default_timezone is None

    def test_init_with_settings(self):
        s = _settings(
            webhooks=[_webhook()],
            crons=[_cron()],
            default_timezone="Australia/Melbourne",
        )
        mgr = TriggerManager(s)
        assert len(mgr.crons) == 1
        assert mgr.crons[0].id == "cr1"
        assert mgr.webhook_for_path("/hooks/test") is not None
        assert mgr.webhook_count == 1
        assert mgr.default_timezone == "Australia/Melbourne"


class TestTriggerManagerUpdate:
    def test_update_replaces_crons(self):
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        assert len(mgr.crons) == 1
        assert mgr.crons[0].id == "a"

        mgr.update(_settings(crons=[_cron("b"), _cron("c")]))
        assert len(mgr.crons) == 2
        ids = {c.id for c in mgr.crons}
        assert ids == {"b", "c"}

    def test_update_replaces_webhooks(self):
        mgr = TriggerManager(_settings(webhooks=[_webhook("wh1", "/hooks/one")]))
        assert mgr.webhook_for_path("/hooks/one") is not None
        assert mgr.webhook_for_path("/hooks/two") is None

        mgr.update(_settings(webhooks=[_webhook("wh2", "/hooks/two")]))
        assert mgr.webhook_for_path("/hooks/one") is None
        assert mgr.webhook_for_path("/hooks/two") is not None

    def test_update_clears_when_empty(self):
        mgr = TriggerManager(
            _settings(
                webhooks=[_webhook()],
                crons=[_cron()],
            )
        )
        assert mgr.webhook_count == 1
        assert len(mgr.crons) == 1

        mgr.update(TriggersSettings())
        assert mgr.webhook_count == 0
        assert mgr.crons == []

    def test_update_timezone(self):
        mgr = TriggerManager(_settings(default_timezone="America/New_York"))
        assert mgr.default_timezone == "America/New_York"

        mgr.update(_settings(default_timezone="Australia/Melbourne"))
        assert mgr.default_timezone == "Australia/Melbourne"

    def test_old_cron_list_unaffected_by_update(self):
        """In-flight iteration safety: old list ref stays valid after update."""
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        old_crons = mgr.crons  # grab reference
        mgr.update(_settings(crons=[_cron("b")]))
        # Old reference should still have the old data.
        assert len(old_crons) == 1
        assert old_crons[0].id == "a"
        # New data via property.
        assert mgr.crons[0].id == "b"


# ── Webhook server with TriggerManager ──────────────────────────────


def test_1117_secret_webhook_ids_skips_unauthenticated() -> None:
    """What a failed reload leaves active with its old secret (#1117)."""
    mgr = TriggerManager(
        _settings(
            webhooks=[
                _webhook("gh", "/hooks/gh"),
                _webhook("hmac", "/hooks/hmac", auth="hmac-sha256"),
                {**_webhook("open", "/hooks/open", auth="none"), "secret": None},
            ]
        )
    )
    assert sorted(mgr.secret_webhook_ids()) == ["gh", "hmac"]
    assert TriggerManager().secret_webhook_ids() == []


class TestWebhookServerWithManager:
    @pytest.mark.anyio
    async def test_health_reflects_manager_count(self):
        settings = _settings(webhooks=[_webhook()])
        mgr = TriggerManager(settings)
        dispatcher = _make_dispatcher()
        app = build_webhook_app(settings, dispatcher, manager=mgr)

        async with TestClient(TestServer(app)) as cl:
            resp = await cl.get("/health")
            data = await resp.json()
            assert data["webhooks"] == 1

            # Hot-reload: add a second webhook.
            mgr.update(
                _settings(
                    webhooks=[
                        _webhook("wh1", "/hooks/one"),
                        _webhook("wh2", "/hooks/two"),
                    ]
                )
            )
            resp = await cl.get("/health")
            data = await resp.json()
            assert data["webhooks"] == 2

    @pytest.mark.anyio
    async def test_new_webhook_accessible_after_update(self):
        settings = _settings(webhooks=[_webhook("wh1", "/hooks/one")])
        mgr = TriggerManager(settings)
        dispatcher = _make_dispatcher()
        app = build_webhook_app(settings, dispatcher, manager=mgr)

        async with TestClient(TestServer(app)) as cl:
            # /hooks/two doesn't exist yet.
            resp = await cl.post(
                "/hooks/two",
                headers={"Authorization": "Bearer tok_456"},
                json={"text": "hi"},
            )
            assert resp.status == 404

            # Hot-reload: add /hooks/two.
            mgr.update(
                _settings(
                    webhooks=[
                        _webhook("wh1", "/hooks/one"),
                        _webhook("wh2", "/hooks/two", secret="tok_456"),
                    ]
                )
            )

            resp = await cl.post(
                "/hooks/two",
                headers={"Authorization": "Bearer tok_456"},
                json={"text": "hi"},
            )
            assert resp.status == 202

    @pytest.mark.anyio
    async def test_removed_webhook_returns_404(self):
        settings = _settings(
            webhooks=[
                _webhook("wh1", "/hooks/one"),
                _webhook("wh2", "/hooks/two"),
            ]
        )
        mgr = TriggerManager(settings)
        dispatcher = _make_dispatcher()
        app = build_webhook_app(settings, dispatcher, manager=mgr)

        async with TestClient(TestServer(app)) as cl:
            # Both exist.
            resp = await cl.post(
                "/hooks/one",
                headers={"Authorization": "Bearer tok_123"},
                json={"text": "hi"},
            )
            assert resp.status == 202

            # Hot-reload: remove /hooks/one.
            mgr.update(_settings(webhooks=[_webhook("wh2", "/hooks/two")]))

            resp = await cl.post(
                "/hooks/one",
                headers={"Authorization": "Bearer tok_123"},
                json={"text": "hi"},
            )
            assert resp.status == 404

    @pytest.mark.anyio
    async def test_webhook_secret_update_takes_effect(self):
        settings = _settings(
            webhooks=[_webhook("wh1", "/hooks/test", secret="old_secret")]
        )
        mgr = TriggerManager(settings)
        dispatcher = _make_dispatcher()
        app = build_webhook_app(settings, dispatcher, manager=mgr)

        async with TestClient(TestServer(app)) as cl:
            # Old secret works.
            resp = await cl.post(
                "/hooks/test",
                headers={"Authorization": "Bearer old_secret"},
                json={"text": "hi"},
            )
            assert resp.status == 202

            # Hot-reload: change secret.
            mgr.update(
                _settings(
                    webhooks=[_webhook("wh1", "/hooks/test", secret="new_secret")]
                )
            )

            # Old secret fails.
            resp = await cl.post(
                "/hooks/test",
                headers={"Authorization": "Bearer old_secret"},
                json={"text": "hi"},
            )
            assert resp.status == 401

            # New secret works.
            resp = await cl.post(
                "/hooks/test",
                headers={"Authorization": "Bearer new_secret"},
                json={"text": "hi"},
            )
            assert resp.status == 202


# ── Cron scheduler with TriggerManager ──────────────────────────────


class TestCronSchedulerWithManager:
    def test_manager_crons_readable(self):
        """Cron scheduler reads manager.crons each tick."""
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b")]))
        assert len(mgr.crons) == 2

        mgr.update(_settings(crons=[_cron("c")]))
        assert len(mgr.crons) == 1
        assert mgr.crons[0].id == "c"

    def test_manager_default_timezone_readable(self):
        mgr = TriggerManager(_settings(default_timezone="America/New_York"))
        assert mgr.default_timezone == "America/New_York"

        mgr.update(_settings(default_timezone="Australia/Melbourne"))
        assert mgr.default_timezone == "Australia/Melbourne"

        mgr.update(_settings())
        assert mgr.default_timezone is None


# ── Helper methods added for rc4: id lists, per-chat filters, remove_cron ──


class TestTriggerManagerHelpers:
    def test_cron_ids_and_webhook_ids_snapshots(self):
        mgr = TriggerManager(
            _settings(
                crons=[_cron("a"), _cron("b")],
                webhooks=[_webhook("h1"), _webhook("h2", path="/hooks/other")],
            )
        )
        assert sorted(mgr.cron_ids()) == ["a", "b"]
        assert sorted(mgr.webhook_ids()) == ["h1", "h2"]

    def test_cron_ids_empty_when_no_crons(self):
        mgr = TriggerManager(_settings())
        assert mgr.cron_ids() == []
        assert mgr.webhook_ids() == []

    def test_crons_for_chat_uses_cron_chat_id(self):
        mgr = TriggerManager(
            _settings(
                crons=[
                    _cron("a", chat_id=111),
                    _cron("b", chat_id=222),
                    _cron("c", chat_id=111),
                ]
            )
        )
        matching = mgr.crons_for_chat(111)
        assert sorted(c.id for c in matching) == ["a", "c"]

    def test_crons_for_chat_falls_back_to_default(self):
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b", chat_id=999)]))
        # Default chat catches crons without chat_id.
        matching = mgr.crons_for_chat(555, default_chat_id=555)
        assert [c.id for c in matching] == ["a"]
        # Non-default chat only sees its explicit match.
        matching = mgr.crons_for_chat(999, default_chat_id=555)
        assert [c.id for c in matching] == ["b"]

    def test_crons_for_chat_no_default_excludes_unset(self):
        """When no default_chat_id is passed, crons with chat_id=None are excluded."""
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b", chat_id=555)]))
        matching = mgr.crons_for_chat(555)
        assert [c.id for c in matching] == ["b"]

    def test_webhooks_for_chat_filters_by_chat_id(self):
        mgr = TriggerManager(
            _settings(
                webhooks=[
                    _webhook("h1", chat_id=111),
                    _webhook("h2", path="/hooks/other", chat_id=222),
                    _webhook("h3", path="/hooks/third", chat_id=111),
                ]
            )
        )
        matching = mgr.webhooks_for_chat(111)
        assert sorted(wh.id for wh in matching) == ["h1", "h3"]

    def test_remove_cron_removes_and_returns_true(self):
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b"), _cron("c")]))
        assert mgr.remove_cron("b") is True
        assert [c.id for c in mgr.crons] == ["a", "c"]

    def test_remove_cron_missing_returns_false(self):
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        assert mgr.remove_cron("missing") is False
        assert [c.id for c in mgr.crons] == ["a"]

    def test_remove_cron_atomic_during_iteration(self):
        """Iterators over the old list keep all entries even after a remove_cron."""
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b"), _cron("c")]))
        snapshot = mgr.crons  # iterator captures this reference
        assert mgr.remove_cron("b") is True
        # Old snapshot still shows all three — list replacement is safe.
        assert [c.id for c in snapshot] == ["a", "b", "c"]
        # New reference reflects the removal.
        assert [c.id for c in mgr.crons] == ["a", "c"]

    def test_remove_cron_then_update_does_not_rehydrate(self):
        """#317: config reload no longer re-activates run_once crons that
        already fired.

        Prior to #317 the manager rehydrated on reload, effectively re-firing
        every one-shot. That was the bug. Now the in-memory fired set is
        consulted on reload regardless of whether a state file is configured,
        so the reload does not re-activate the cron."""
        mgr = TriggerManager(_settings(crons=[_cron("a", run_once=True)]))
        assert mgr.remove_cron("a") is True
        assert mgr.cron_ids() == []
        mgr.update(_settings(crons=[_cron("a", run_once=True)]))
        assert mgr.cron_ids() == []
        assert mgr.fired_run_once_ids() == ["a"]


# ── #294: master pause toggle ────────────────────────────────────────────


class TestPauseToggle:
    def test_default_is_active(self) -> None:
        mgr = TriggerManager()
        assert mgr.is_paused is False

    def test_pause_sets_paused(self) -> None:
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        assert mgr.pause() is True
        assert mgr.is_paused is True

    def test_pause_idempotent(self) -> None:
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        mgr.pause()
        # Second call returns False — state didn't change.
        assert mgr.pause() is False
        assert mgr.is_paused is True

    def test_resume_clears_paused(self) -> None:
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        mgr.pause()
        assert mgr.resume() is True
        assert mgr.is_paused is False

    def test_resume_idempotent(self) -> None:
        mgr = TriggerManager(_settings(crons=[_cron("a")]))
        # Already active.
        assert mgr.resume() is False
        assert mgr.is_paused is False

    def test_pause_does_not_modify_crons(self) -> None:
        mgr = TriggerManager(_settings(crons=[_cron("a"), _cron("b")]))
        mgr.pause()
        # Pause is a runtime gate; the cron list itself is untouched so
        # /config can still display counts and resume restores firing.
        assert [c.id for c in mgr.crons] == ["a", "b"]

    @pytest.mark.anyio
    async def test_paused_webhook_returns_503(self) -> None:
        mgr = TriggerManager(_settings(webhooks=[_webhook("h1")]))
        mgr.pause()

        @dataclass
        class _DispatcherStub:
            calls: list[Any] = field(default_factory=list)

            async def dispatch_webhook(self, *a: Any, **kw: Any) -> None:
                self.calls.append((a, kw))

        dispatcher = _DispatcherStub()
        app = build_webhook_app(_settings(), dispatcher, manager=mgr)
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/hooks/test",
                data=b"{}",
                headers={
                    "Authorization": "Bearer tok_123",
                    "Content-Type": "application/json",
                },
            )
            assert resp.status == 503
            # Health endpoint reflects paused state.
            health = await client.get("/health")
            body = await health.json()
            assert body["paused"] is True
            assert body["status"] == "paused"
        # Webhook dispatch was NOT invoked while paused.
        assert dispatcher.calls == []


# ── #382: hot-reload guard for unauthenticated webhooks on public bind ──


class TestUnauthenticatedReloadGuard:
    def _open_settings(self, **overrides: Any) -> TriggersSettings:
        base: dict[str, Any] = {
            "enabled": True,
            "server": {"host": "0.0.0.0", "port": 9876},
            "webhooks": [
                {
                    "id": "open",
                    "path": "/hooks/open",
                    "auth": "none",
                    "prompt_template": "Event: {{text}}",
                }
            ],
        }
        base.update(overrides)
        return parse_trigger_config(base)

    def test_reload_drops_unauthenticated_route_on_public_bind(self):
        mgr = TriggerManager()
        mgr.update(self._open_settings())
        # The auth=none route must NOT be registered on a non-loopback bind.
        assert mgr.webhook_for_path("/hooks/open") is None
        assert "open" not in mgr.webhook_ids()

    def test_reload_keeps_route_with_optin(self):
        mgr = TriggerManager()
        mgr.update(self._open_settings(allow_unauthenticated_webhooks=True))
        assert mgr.webhook_for_path("/hooks/open") is not None

    def test_reload_keeps_route_on_loopback(self):
        mgr = TriggerManager()
        mgr.update(self._open_settings(server={"host": "127.0.0.1", "port": 9876}))
        assert mgr.webhook_for_path("/hooks/open") is not None

    def test_reload_logs_refusal(self):
        from structlog.testing import capture_logs

        mgr = TriggerManager()
        with capture_logs() as logs:
            mgr.update(self._open_settings())
        refused = [
            r for r in logs if r["event"] == "triggers.server.refused_unauthenticated"
        ]
        assert refused
        assert refused[0]["webhook_ids"] == ["open"]


# ── #1119: [triggers.server] exposed + trusted_proxy_header on reload ──


class TestExposedReload1119:
    def _open(self, **server: Any) -> TriggersSettings:
        return _settings(
            server={"host": "127.0.0.1", **server},
            webhooks=[
                _webhook("authed", "/hooks/authed"),
                {
                    "id": "open",
                    "path": "/hooks/open",
                    "auth": "none",
                    "prompt_template": "Event: {{text}}",
                },
            ],
        )

    def test_exposed_drops_unauthenticated_route_on_loopback(self):
        from structlog.testing import capture_logs

        mgr = TriggerManager()
        with capture_logs() as logs:
            mgr.update(self._open(exposed=True))
        assert mgr.webhook_for_path("/hooks/open") is None
        assert mgr.webhook_for_path("/hooks/authed") is not None
        refused = [
            r for r in logs if r["event"] == "triggers.server.refused_unauthenticated"
        ]
        assert refused and refused[0]["webhook_ids"] == ["open"]
        assert refused[0]["exposed"] is True

    def test_exposed_overrides_the_local_demo_optin(self):
        mgr = TriggerManager()
        settings = self._open(exposed=True).model_copy(
            update={"allow_unauthenticated_webhooks": True}
        )
        mgr.update(settings)
        assert mgr.webhook_for_path("/hooks/open") is None

    def test_reload_to_exposed_removes_a_live_route(self):
        mgr = TriggerManager(self._open())
        assert mgr.webhook_for_path("/hooks/open") is not None
        mgr.update(self._open(exposed=True))
        assert mgr.webhook_for_path("/hooks/open") is None

    def test_1146_refused_webhook_ids_track_each_update(self):
        """#1146: the refused ids are exposed so the reload can announce them."""
        mgr = TriggerManager(self._open())
        assert mgr.refused_webhook_ids == ()
        mgr.update(self._open(exposed=True))
        assert mgr.refused_webhook_ids == ("open",)
        mgr.update(self._open())
        assert mgr.refused_webhook_ids == ()

    def test_trusted_proxy_header_only_in_effect_when_exposed(self):
        mgr = TriggerManager(self._open(trusted_proxy_header="CF-Connecting-IP"))
        assert mgr.trusted_proxy_header is None
        mgr.update(
            _settings(server={"exposed": True, "trusted_proxy_header": "X-Real-IP"})
        )
        assert mgr.trusted_proxy_header == "X-Real-IP"
        mgr.update(_settings())
        assert mgr.trusted_proxy_header is None

    def test_header_without_exposed_warns(self):
        from structlog.testing import capture_logs

        with capture_logs() as logs:
            TriggerManager(_settings(server={"trusted_proxy_header": "X-Real-IP"}))
        hits = [
            r
            for r in logs
            if r["event"] == "triggers.server.trusted_proxy_header_ignored"
        ]
        assert hits and hits[0]["log_level"] == "warning"
        assert hits[0]["header"] == "X-Real-IP"

    @pytest.mark.anyio
    async def test_trusted_header_hot_reloads_into_the_live_server(self):
        settings = _settings(
            server={"rate_limit": 2}, webhooks=[_webhook("a", "/hooks/a")]
        )
        mgr = TriggerManager(settings)
        app = build_webhook_app(settings, _make_dispatcher(), manager=mgr)
        bad = {"Authorization": "Bearer wrong"}

        async def _flood(cl) -> list[int]:
            return [
                (
                    await cl.post(
                        "/hooks/a",
                        headers=bad | {"CF-Connecting-IP": f"203.0.113.{i}"},
                        json={},
                    )
                ).status
                for i in range(3)
            ]

        async with TestClient(TestServer(app)) as cl:
            # Not exposed: the header is ignored, one shared loopback bucket.
            assert await _flood(cl) == [401, 401, 429]
            mgr.update(
                _settings(
                    server={
                        "rate_limit": 2,
                        "exposed": True,
                        "trusted_proxy_header": "CF-Connecting-IP",
                    },
                    webhooks=[_webhook("a", "/hooks/a")],
                )
            )
            # The same IPs already spent nothing of their own buckets.
            assert await _flood(cl) == [401, 401, 401]


# ── #601: startup count alignment ────────────────────────────────────────


class Test601CountAlignment:
    """#601: the ``triggers.enabled`` startup log (telegram/loop.py) now
    reports ``crons=len(manager.crons)`` alongside
    ``crons_configured=len(settings.crons)`` so it agrees with
    ``triggers.manager.updated`` / ``triggers.cron.started``. This locks the
    divergence semantics those fields rely on: active == configured minus
    run_once entries already spent per the persisted fired-state."""

    def test_active_vs_configured_divergence_is_fired_run_once(self):
        settings = _settings(crons=[_cron("a"), _cron("b", run_once=True), _cron("c")])
        mgr = TriggerManager(settings)
        assert len(mgr.crons) == len(settings.crons) == 3

        # The one-shot fires and is retired…
        assert mgr.remove_cron("b") is True
        # …and a config reload of the SAME toml keeps it retired: the raw
        # settings still list 3 crons, the manager loads 2. This is the
        # benign 15-vs-12 shape from the lba-1 startup logs.
        mgr.update(settings)
        assert len(mgr.crons) == 2
        assert len(settings.crons) == 3
        assert mgr.fired_run_once_ids() == ["b"]


# ── #1585: reload checks auth="none" against the server it is bound to ──


class TestBoundServerReload1585:
    @staticmethod
    def _open(**server: Any) -> TriggersSettings:
        return _settings(
            server={"host": "127.0.0.1", **server},
            webhooks=[
                {
                    "id": "open",
                    "path": "/hooks/open",
                    "auth": "none",
                    "prompt_template": "Event: {{text}}",
                }
            ],
        )

    def test_public_bind_then_reload_to_loopback_still_refused(self):
        mgr = TriggerManager(self._open(host="0.0.0.0"))
        assert mgr.webhook_for_path("/hooks/open") is None
        mgr.update(self._open())
        assert mgr.webhook_for_path("/hooks/open") is None
        assert mgr.refused_webhook_ids == ("open",)

    def test_exposed_then_reload_unexposed_still_refused(self):
        from structlog.testing import capture_logs

        mgr = TriggerManager(self._open(exposed=True))
        with capture_logs() as logs:
            mgr.update(self._open())
        assert mgr.webhook_for_path("/hooks/open") is None
        assert mgr.exposed is True
        refused = [
            r for r in logs if r["event"] == "triggers.server.refused_unauthenticated"
        ]
        assert refused and refused[0]["exposed"] is True
        restart = [r for r in logs if r["event"] == "config.reload.restart_required"]
        assert restart and restart[0]["key"] == "triggers.server"

    def test_loopback_bind_reload_to_public_refused(self):
        mgr = TriggerManager(self._open())
        assert mgr.webhook_for_path("/hooks/open") is not None
        mgr.update(self._open(host="0.0.0.0"))
        assert mgr.webhook_for_path("/hooks/open") is None

    def test_unchanged_loopback_reload_keeps_route_and_logs_no_restart(self):
        from structlog.testing import capture_logs

        mgr = TriggerManager(self._open())
        with capture_logs() as logs:
            mgr.update(self._open())
        assert mgr.webhook_for_path("/hooks/open") is not None
        assert mgr.exposed is False
        assert not [r for r in logs if r["event"] == "config.reload.restart_required"]
