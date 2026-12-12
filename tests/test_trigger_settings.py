"""Tests for trigger configuration models."""

from __future__ import annotations

import pytest
from pydantic import ConfigDict, ValidationError

from untether.triggers.settings import (
    CronConfig,
    TriggerServerSettings,
    TriggersSettings,
    WebhookConfig,
    parse_trigger_config,
)


class TestTriggerServerSettings:
    def test_defaults(self):
        s = TriggerServerSettings()
        assert s.host == "127.0.0.1"
        assert s.port == 9876
        assert s.rate_limit == 60
        assert s.max_body_bytes == 1_048_576

    def test_custom_values(self):
        s = TriggerServerSettings(host="0.0.0.0", port=8080, rate_limit=120)
        assert s.host == "0.0.0.0"
        assert s.port == 8080
        assert s.rate_limit == 120

    def test_port_range_validation(self):
        with pytest.raises(ValidationError):
            TriggerServerSettings(port=0)
        with pytest.raises(ValidationError):
            TriggerServerSettings(port=70000)


class TestWebhookConfig:
    def test_basic_bearer(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            secret="tok_123",
            prompt_template="Hello {{name}}",
        )
        assert w.auth == "bearer"
        assert w.project is None
        assert w.engine is None
        assert w.chat_id is None

    def test_hmac_auth(self):
        w = WebhookConfig(
            id="gh",
            path="/hooks/gh",
            auth="hmac-sha256",
            secret="whsec_abc",
            prompt_template="Deploy: {{ref}}",
        )
        assert w.auth == "hmac-sha256"

    def test_no_auth(self):
        w = WebhookConfig(
            id="open",
            path="/hooks/open",
            auth="none",
            prompt_template="Ping",
        )
        assert w.auth == "none"
        assert w.secret is None

    def test_path_must_start_with_slash(self):
        with pytest.raises(ValidationError, match="must start with"):
            WebhookConfig(
                id="bad",
                path="hooks/noslash",
                secret="tok_1",
                prompt_template="Hello",
            )

    def test_path_health_rejected(self):
        with pytest.raises(ValidationError, match="reserved"):
            WebhookConfig(
                id="bad",
                path="/health",
                secret="tok_1",
                prompt_template="Hello",
            )

    def test_path_special_chars_rejected(self):
        with pytest.raises(ValidationError, match="alphanumeric"):
            WebhookConfig(
                id="bad",
                path="/hooks/<script>",
                secret="tok_1",
                prompt_template="Hello",
            )

    def test_path_valid_chars_accepted(self):
        w = WebhookConfig(
            id="ok",
            path="/hooks/my-webhook_v2.0",
            secret="tok_1",
            prompt_template="Hello",
        )
        assert w.path == "/hooks/my-webhook_v2.0"

    def test_auth_requires_secret(self):
        with pytest.raises(ValidationError, match="secret is required"):
            WebhookConfig(
                id="bad",
                path="/hooks/bad",
                auth="bearer",
                prompt_template="Fail",
            )

    def test_hmac_requires_secret(self):
        with pytest.raises(ValidationError, match="secret is required"):
            WebhookConfig(
                id="bad",
                path="/hooks/bad",
                auth="hmac-sha256",
                prompt_template="Fail",
            )

    def test_full_config(self):
        w = WebhookConfig(
            id="full",
            path="/hooks/full",
            project="myapp",
            engine="claude",
            chat_id=-100123,
            auth="bearer",
            secret="tok_xyz",
            prompt_template="Alert: {{text}}",
            event_filter="push",
        )
        assert w.project == "myapp"
        assert w.engine == "claude"
        assert w.chat_id == -100123
        assert w.event_filter == "push"


class TestCronConfig:
    def test_basic(self):
        c = CronConfig(
            id="daily",
            schedule="0 9 * * 1-5",
            prompt="Review PRs",
        )
        assert c.id == "daily"
        assert c.project is None

    def test_with_project(self):
        c = CronConfig(
            id="weekly",
            schedule="0 10 * * 1",
            project="infra",
            engine="codex",
            prompt="Check deps",
        )
        assert c.project == "infra"
        assert c.engine == "codex"

    def test_with_timezone(self):
        c = CronConfig(
            id="melb",
            schedule="0 8 * * *",
            timezone="Australia/Melbourne",
            prompt="Good morning",
        )
        assert c.timezone == "Australia/Melbourne"

    def test_timezone_none_by_default(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi")
        assert c.timezone is None

    def test_run_once_default_false(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi")
        assert c.run_once is False

    def test_run_once_true_accepted(self):
        c = CronConfig(
            id="deploy-check", schedule="0 15 * * *", prompt="Hi", run_once=True
        )
        assert c.run_once is True

    def test_invalid_timezone_rejected(self):
        with pytest.raises(ValidationError, match="unknown timezone"):
            CronConfig(
                id="bad",
                schedule="* * * * *",
                timezone="Australia/Melborne",
                prompt="Nope",
            )

    # #330: per-cron permission_mode override
    def test_permission_mode_default_none(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi")
        assert c.permission_mode is None

    @pytest.mark.parametrize(
        "mode", ["default", "plan", "auto", "acceptEdits", "bypassPermissions"]
    )
    def test_permission_mode_accepts_valid_claude_values(self, mode: str):
        c = CronConfig(
            id="cr",
            schedule="* * * * *",
            engine="claude",
            prompt="Hi",
            permission_mode=mode,
        )
        assert c.permission_mode == mode

    def test_permission_mode_rejects_unknown_value_for_claude(self):
        with pytest.raises(ValidationError, match="unknown permission_mode"):
            CronConfig(
                id="cr",
                schedule="* * * * *",
                engine="claude",
                prompt="Hi",
                permission_mode="yoloMode",
            )

    @pytest.mark.parametrize("mode", ["workspace", "ask", "plan", "full"])
    def test_cron_antigravity_permission_mode_validated(self, mode):
        c = CronConfig(
            id="cr",
            schedule="* * * * *",
            engine="antigravity",
            prompt="Hi",
            permission_mode=mode,
        )
        assert c.permission_mode == mode

    @pytest.mark.parametrize("mode", ["yolo", "accept-edits", "bypassPermissions"])
    def test_cron_antigravity_permission_mode_rejects_unknown(self, mode):
        with pytest.raises(ValidationError, match="unknown permission_mode"):
            CronConfig(
                id="cr",
                schedule="* * * * *",
                engine="antigravity",
                prompt="Hi",
                permission_mode=mode,
            )

    def test_permission_mode_accepts_anything_for_unknown_engine(self):
        # Forward-compatible behaviour: engines not in
        # VALID_PERMISSION_MODES_BY_ENGINE accept any non-empty string; the
        # runner silently no-ops. See #331 / #332 for the path to strict
        # validation on Codex/Gemini/OpenCode/Pi/AMP.
        c = CronConfig(
            id="cr",
            schedule="* * * * *",
            engine="opencode",
            prompt="Hi",
            permission_mode="anything-goes",
        )
        assert c.permission_mode == "anything-goes"

    def test_permission_mode_accepts_anything_when_engine_unset(self):
        c = CronConfig(
            id="cr",
            schedule="* * * * *",
            prompt="Hi",
            permission_mode="anything",
        )
        assert c.permission_mode == "anything"


class TestCronModelReasoning:
    """#743: per-cron model / reasoning overrides."""

    def test_743_model_default_none(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi")
        assert c.model is None

    def test_743_reasoning_default_none(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi")
        assert c.reasoning is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("sonnet", "sonnet"),
            ("claude-sonnet-5", "claude-sonnet-5"),
            ("openai/gpt-5", "openai/gpt-5"),
            ("  haiku  ", "haiku"),
        ],
    )
    def test_743_model_accepted_free_form(self, raw: str, expected: str):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi", model=raw)
        assert c.model == expected

    @pytest.mark.parametrize(
        "bad", ["", "   ", "-p", "--model", "son net", "a\tb", "x\x07"]
    )
    def test_743_model_rejects_leading_dash_and_whitespace(self, bad: str):
        with pytest.raises(ValidationError):
            CronConfig(id="x", schedule="* * * * *", prompt="Hi", model=bad)

    @pytest.mark.parametrize(
        ("engine", "level"),
        [("claude", lvl) for lvl in ("low", "medium", "high", "xhigh", "max")]
        + [("codex", lvl) for lvl in ("low", "medium", "high", "xhigh")],
    )
    def test_743_reasoning_valid_for_explicit_engine(self, engine: str, level: str):
        c = CronConfig(
            id="x", schedule="* * * * *", prompt="Hi", engine=engine, reasoning=level
        )
        assert c.reasoning == level

    def test_cron_antigravity_reasoning_high_accepted(self):
        """#558 phase 05: agy joins the reasoning engines; #1475: with
        `agy --effort`'s own list (low to max), never Codex's ultra."""
        for level in ("high", "xhigh"):
            c = CronConfig(
                id="x",
                schedule="* * * * *",
                prompt="Hi",
                engine="antigravity",
                reasoning=level,
            )
            assert c.reasoning == level
        with pytest.raises(ValidationError, match="allowed values"):
            CronConfig(
                id="x",
                schedule="* * * * *",
                prompt="Hi",
                engine="antigravity",
                reasoning="ultra",
            )

    def test_743_reasoning_normalised_to_lower_case(self):
        c = CronConfig(
            id="x", schedule="* * * * *", prompt="Hi", engine="claude", reasoning="HIGH"
        )
        assert c.reasoning == "high"

    @pytest.mark.parametrize(
        ("engine", "level"),
        [("codex", "minimal"), ("claude", "minimal"), ("claude", "ultracode")],
    )
    def test_743_reasoning_rejected_for_explicit_engine(self, engine: str, level: str):
        with pytest.raises(ValidationError, match="allowed values"):
            CronConfig(
                id="x",
                schedule="* * * * *",
                prompt="Hi",
                engine=engine,
                reasoning=level,
            )

    def test_743_reasoning_rejected_for_engine_without_reasoning(self):
        with pytest.raises(ValidationError, match="not supported for engine"):
            CronConfig(
                id="x",
                schedule="* * * * *",
                prompt="Hi",
                engine="gemini",
                reasoning="high",
            )

    def test_1519_pi_and_opencode_reasoning(self):
        """#1519: Pi takes its `--thinking` levels; OpenCode any safe variant."""
        for engine, level in (("pi", "off"), ("pi", "minimal"), ("opencode", "max")):
            c = CronConfig(
                id="x",
                schedule="* * * * *",
                prompt="Hi",
                engine=engine,
                reasoning=level,
            )
            assert c.reasoning == level
        c = CronConfig(
            id="x",
            schedule="* * * * *",
            prompt="Hi",
            engine="opencode",
            reasoning="Custom-Variant",
        )
        assert c.reasoning == "custom-variant"
        for engine, level in (("pi", "ultra"), ("opencode", "-x")):
            with pytest.raises(ValidationError, match="allowed values"):
                CronConfig(
                    id="x",
                    schedule="* * * * *",
                    prompt="Hi",
                    engine=engine,
                    reasoning=level,
                )

    def test_743_reasoning_engine_unset_uses_global_table(self):
        c = CronConfig(id="x", schedule="* * * * *", prompt="Hi", reasoning="high")
        assert c.reasoning == "high"
        for bad in ("minimal", "bogus"):
            with pytest.raises(ValidationError, match="any engine"):
                CronConfig(id="x", schedule="* * * * *", prompt="Hi", reasoning=bad)

    def test_743_existing_cron_without_fields_parses_unchanged(self):
        raw = {
            "id": "nightly",
            "schedule": "0 6 * * *",
            "project": "p",
            "engine": "claude",
            "chat_id": -100,
            "prompt": "go",
            "timezone": "Australia/Melbourne",
            "run_once": False,
            "permission_mode": "auto",
        }
        c = CronConfig(**raw)
        assert c.model_dump(exclude_none=True) == raw


class TestTriggersSettings:
    def test_disabled_by_default(self):
        s = TriggersSettings()
        assert s.enabled is False
        assert s.webhooks == []
        assert s.crons == []

    def test_enabled_with_webhooks(self):
        s = TriggersSettings(
            enabled=True,
            webhooks=[
                WebhookConfig(
                    id="test",
                    path="/hooks/test",
                    secret="tok_123",
                    prompt_template="Hello",
                )
            ],
        )
        assert s.enabled is True
        assert len(s.webhooks) == 1

    def test_duplicate_webhook_ids_rejected(self):
        with pytest.raises(ValidationError, match="webhook ids must be unique"):
            TriggersSettings(
                enabled=True,
                webhooks=[
                    WebhookConfig(
                        id="dup",
                        path="/hooks/a",
                        secret="tok_1",
                        prompt_template="A",
                    ),
                    WebhookConfig(
                        id="dup",
                        path="/hooks/b",
                        secret="tok_2",
                        prompt_template="B",
                    ),
                ],
            )

    def test_duplicate_webhook_paths_rejected(self):
        with pytest.raises(ValidationError, match="webhook paths must be unique"):
            TriggersSettings(
                enabled=True,
                webhooks=[
                    WebhookConfig(
                        id="a",
                        path="/hooks/shared",
                        secret="tok_1",
                        prompt_template="A",
                    ),
                    WebhookConfig(
                        id="b",
                        path="/hooks/shared",
                        secret="tok_2",
                        prompt_template="B",
                    ),
                ],
            )

    def test_default_timezone(self):
        s = TriggersSettings(default_timezone="Australia/Melbourne")
        assert s.default_timezone == "Australia/Melbourne"

    def test_default_timezone_none_by_default(self):
        s = TriggersSettings()
        assert s.default_timezone is None

    def test_invalid_default_timezone_rejected(self):
        with pytest.raises(ValidationError, match="unknown timezone"):
            TriggersSettings(default_timezone="Not/A/Timezone")

    def test_duplicate_cron_ids_rejected(self):
        with pytest.raises(ValidationError, match="cron ids must be unique"):
            TriggersSettings(
                enabled=True,
                crons=[
                    CronConfig(id="dup", schedule="* * * * *", prompt="A"),
                    CronConfig(id="dup", schedule="0 * * * *", prompt="B"),
                ],
            )


class TestParseTriggerConfig:
    def test_parse_valid(self):
        raw = {
            "enabled": True,
            "server": {"port": 8080},
            "webhooks": [
                {
                    "id": "test",
                    "path": "/hooks/test",
                    "secret": "abc",
                    "prompt_template": "Hello",
                }
            ],
        }
        s = parse_trigger_config(raw)
        assert s.enabled is True
        assert s.server.port == 8080
        assert len(s.webhooks) == 1

    def test_parse_empty(self):
        s = parse_trigger_config({})
        assert s.enabled is False

    def test_parse_invalid_raises(self):
        with pytest.raises(ValidationError):
            parse_trigger_config({"server": {"port": "not_a_number"}})


class TestWebhookActionValidation:
    """Validate action-specific required fields."""

    def test_default_action_is_agent_run(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            prompt_template="Hello",
        )
        assert w.action == "agent_run"

    def test_agent_run_requires_prompt_template(self):
        with pytest.raises(ValidationError, match="prompt_template is required"):
            WebhookConfig(
                id="test",
                path="/hooks/test",
                auth="none",
                action="agent_run",
            )

    def test_file_write_requires_file_path(self):
        with pytest.raises(ValidationError, match="file_path is required"):
            WebhookConfig(
                id="test",
                path="/hooks/test",
                auth="none",
                action="file_write",
            )

    def test_file_write_valid(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="file_write",
            file_path="/tmp/output.json",
        )
        assert w.action == "file_write"
        assert w.file_path == "/tmp/output.json"

    def test_http_forward_requires_forward_url(self):
        with pytest.raises(ValidationError, match="forward_url is required"):
            WebhookConfig(
                id="test",
                path="/hooks/test",
                auth="none",
                action="http_forward",
            )

    def test_http_forward_valid(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="http_forward",
            forward_url="https://example.com/events",
        )
        assert w.action == "http_forward"
        assert w.forward_url == "https://example.com/events"

    def test_notify_only_requires_message_template(self):
        with pytest.raises(ValidationError, match="message_template is required"):
            WebhookConfig(
                id="test",
                path="/hooks/test",
                auth="none",
                action="notify_only",
            )

    def test_notify_only_valid(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="notify_only",
            message_template="Alert: {{event}}",
        )
        assert w.action == "notify_only"
        assert w.message_template == "Alert: {{event}}"

    def test_backward_compat_existing_config(self):
        """Existing configs without action field still work."""
        w = WebhookConfig(
            id="legacy",
            path="/hooks/legacy",
            auth="bearer",
            secret="tok_123",
            prompt_template="Hello {{name}}",
        )
        assert w.action == "agent_run"
        assert w.prompt_template == "Hello {{name}}"

    def test_forward_headers_accepted(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="http_forward",
            forward_url="https://example.com",
            forward_headers={"Authorization": "Bearer tok_123"},
        )
        assert w.forward_headers == {"Authorization": "Bearer tok_123"}

    def test_on_conflict_values(self):
        for conflict in ("overwrite", "append_timestamp", "error"):
            w = WebhookConfig(
                id="test",
                path="/hooks/test",
                auth="none",
                action="file_write",
                file_path="/tmp/out.json",
                on_conflict=conflict,
            )
            assert w.on_conflict == conflict

    def test_notify_flags(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="file_write",
            file_path="/tmp/out.json",
            notify_on_success=True,
            notify_on_failure=True,
        )
        assert w.notify_on_success is True
        assert w.notify_on_failure is True

    def test_multipart_defaults(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            action="file_write",
            file_path="/tmp/out.json",
        )
        assert w.accept_multipart is False
        assert w.file_destination is None
        assert w.max_file_size_bytes == 52_428_800

    def test_multipart_enabled(self):
        w = WebhookConfig(
            id="test",
            path="/hooks/test",
            auth="none",
            prompt_template="Process {{form.batch_id}}",
            accept_multipart=True,
            file_destination="~/uploads/{{form.date}}/{{file.filename}}",
            max_file_size_bytes=10_000_000,
        )
        assert w.accept_multipart is True
        assert w.file_destination is not None
        assert w.max_file_size_bytes == 10_000_000


class TestCronConfigFetch:
    """Tests for CronConfig with fetch block."""

    def test_cron_with_fetch(self):
        c = CronConfig(
            id="daily",
            schedule="0 9 * * 1-5",
            prompt_template="Issues: {{fetch_result}}",
            fetch={
                "type": "http_get",
                "url": "https://api.github.com/issues",
            },
        )
        assert c.fetch is not None
        assert c.fetch.type == "http_get"
        assert c.fetch.url == "https://api.github.com/issues"

    def test_cron_prompt_or_template_required(self):
        with pytest.raises(ValidationError, match="either prompt or prompt_template"):
            CronConfig(
                id="bad",
                schedule="* * * * *",
            )

    def test_cron_prompt_template_without_fetch(self):
        c = CronConfig(
            id="test",
            schedule="* * * * *",
            prompt_template="Static template",
        )
        assert c.prompt is None
        assert c.prompt_template == "Static template"

    def test_cron_backward_compat_prompt_only(self):
        c = CronConfig(
            id="legacy",
            schedule="0 9 * * *",
            prompt="Review PRs",
        )
        assert c.prompt == "Review PRs"
        assert c.fetch is None


# ── #894: project-only triggers fall back to the transport default chat ──


def _fallback_settings(**cron_overrides) -> TriggersSettings:
    cron = {"id": "nightly", "schedule": "0 2 * * *", "prompt": "hi"}
    cron.update(cron_overrides)
    return parse_trigger_config({"enabled": True, "crons": [cron]})


_PROJECT_CHATS = {"myapp": -100555, "same": 123}


def _project_chat_id(project: str) -> int | None:
    return _PROJECT_CHATS.get(project.lower())


_WEBHOOK_WITH_PROJECT = {
    "enabled": True,
    "webhooks": [
        {
            "id": "gh",
            "path": "/hooks/gh",
            "auth": "none",
            "prompt_template": "x",
            "project": "myapp",
        }
    ],
}


class TestChatFallback:
    def test_project_cron_without_chat_id_is_flagged(self):
        from untether.triggers.settings import find_trigger_chat_fallbacks

        found = find_trigger_chat_fallbacks(
            _fallback_settings(project="myapp"),
            default_chat_id=123,
            project_chat_id=_project_chat_id,
        )
        assert [
            (f.kind, f.trigger_id, f.project, f.project_chat_id) for f in found
        ] == [("cron", "nightly", "myapp", -100555)]

    def test_project_alias_is_case_insensitive(self):
        from untether.triggers.settings import find_trigger_chat_fallbacks

        found = find_trigger_chat_fallbacks(
            _fallback_settings(project="MyApp"),
            default_chat_id=123,
            project_chat_id=_project_chat_id,
        )
        assert len(found) == 1

    @pytest.mark.parametrize(
        "overrides",
        [
            {"project": "myapp", "chat_id": -100555},  # explicit chat_id
            {"project": "myapp", "chat_id": 123},  # explicit, even if default
            {"project": "same"},  # project chat IS the default chat
            {"project": "unbound"},  # project has no bound chat
            {},  # no project at all
        ],
    )
    def test_not_flagged(self, overrides):
        from untether.triggers.settings import find_trigger_chat_fallbacks

        assert (
            find_trigger_chat_fallbacks(
                _fallback_settings(**overrides),
                default_chat_id=123,
                project_chat_id=_project_chat_id,
            )
            == []
        )

    def test_webhook_flagged_too(self):
        from untether.triggers.settings import find_trigger_chat_fallbacks

        found = find_trigger_chat_fallbacks(
            parse_trigger_config(_WEBHOOK_WITH_PROJECT),
            default_chat_id=123,
            project_chat_id=_project_chat_id,
        )
        assert [(f.kind, f.trigger_id) for f in found] == [("webhook", "gh")]

    def test_warn_logs_once_per_trigger(self):
        from structlog.testing import capture_logs

        from untether.triggers.settings import warn_trigger_chat_fallbacks

        warned: set = set()
        settings = _fallback_settings(project="myapp")
        with capture_logs() as logs:
            for _ in range(3):  # startup + two reloads
                warn_trigger_chat_fallbacks(
                    settings,
                    default_chat_id=123,
                    project_chat_id=_project_chat_id,
                    warned=warned,
                )
        hits = [e for e in logs if e["event"] == "trigger.cron.chat_fallback"]
        assert len(hits) == 1
        assert hits[0]["log_level"] == "warning"
        assert hits[0]["cron_id"] == "nightly"
        assert hits[0]["project"] == "myapp"
        assert hits[0]["project_chat_id"] == -100555
        assert hits[0]["default_chat_id"] == 123

    def test_warn_webhook_event_name(self):
        from structlog.testing import capture_logs

        from untether.triggers.settings import warn_trigger_chat_fallbacks

        with capture_logs() as logs:
            warn_trigger_chat_fallbacks(
                parse_trigger_config(_WEBHOOK_WITH_PROJECT),
                default_chat_id=123,
                project_chat_id=_project_chat_id,
                warned=set(),
            )
        hits = [e for e in logs if e["event"] == "trigger.webhook.chat_fallback"]
        assert len(hits) == 1
        assert hits[0]["webhook_id"] == "gh"


# ── #1117: per-trigger isolation, secret hygiene, short-secret warning ──

_LEAKY_SECRET = "s3cretVALUE123-do-not-log-me"


def _cron(cron_id: str, **extra) -> dict:
    return {"id": cron_id, "schedule": "0 9 * * *", "prompt": "hi", **extra}


def _webhook(webhook_id: str, **extra) -> dict:
    return {
        "id": webhook_id,
        "path": f"/hooks/{webhook_id}",
        "secret": "x" * 40,
        "prompt_template": "hi",
        **extra,
    }


def _assert_secret_absent(text: str) -> None:
    # Any 6-char window of the secret, so a truncated repr can't hide it.
    for start in range(len(_LEAKY_SECRET) - 5):
        assert _LEAKY_SECRET[start : start + 6] not in text, text


class TestTriggerIsolation1117:
    def test_one_invalid_cron_keeps_the_valid_ones(self):
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {
                "enabled": True,
                "crons": [
                    _cron("good-a"),
                    {"id": "broken", "schedule": "0 9 * * *"},  # no prompt
                    _cron("good-b"),
                ],
            }
        )
        assert [c.id for c in parsed.settings.crons] == ["good-a", "good-b"]
        assert [(i.kind, i.trigger_id) for i in parsed.invalid] == [("cron", "broken")]
        assert "prompt" in parsed.invalid[0].error

    def test_unknown_key_in_one_cron_disables_only_that_cron(self):
        """The upgrade trap: a key the running version doesn't know yet."""
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {"crons": [_cron("new", future_key=1), _cron("old")]}
        )
        assert [c.id for c in parsed.settings.crons] == ["old"]
        assert parsed.invalid[0].trigger_id == "new"
        assert "future_key" in parsed.invalid[0].error

    def test_one_invalid_webhook_keeps_the_valid_ones(self):
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {
                "webhooks": [
                    _webhook("ok"),
                    _webhook("bad", path="no-slash"),
                ]
            }
        )
        assert [w.id for w in parsed.settings.webhooks] == ["ok"]
        assert [(i.kind, i.trigger_id) for i in parsed.invalid] == [("webhook", "bad")]

    def test_entry_without_usable_id_is_labelled_by_index(self):
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated({"crons": [_cron("a"), "oops"]})
        assert parsed.invalid[0].trigger_id == "crons[1]"

    def test_parse_trigger_config_drops_invalid_entries(self):
        s = parse_trigger_config({"crons": [_cron("a"), {"id": "b"}]})
        assert [c.id for c in s.crons] == ["a"]

    def test_server_error_still_fails_the_whole_block(self):
        with pytest.raises(ValidationError):
            parse_trigger_config({"server": {"port": "x"}, "crons": [_cron("a")]})

    def test_duplicate_ids_still_fail_the_whole_block(self):
        with pytest.raises(ValidationError, match="cron ids must be unique"):
            parse_trigger_config({"crons": [_cron("a"), _cron("a")]})

    def test_unknown_triggers_key_still_fails_the_whole_block(self):
        with pytest.raises(ValidationError):
            parse_trigger_config({"bogus": True, "crons": [_cron("a")]})


class TestWebhookSecretHygiene1117:
    def test_secret_is_secretstr(self):
        from pydantic import SecretStr

        w = WebhookConfig.model_validate(_webhook("a", secret=f"  {_LEAKY_SECRET}  "))
        assert isinstance(w.secret, SecretStr)
        assert w.secret.get_secret_value() == _LEAKY_SECRET  # stripped
        _assert_secret_absent(repr(w))
        _assert_secret_absent(str(w.model_dump()))

    def test_blank_secret_rejected(self):
        with pytest.raises(ValidationError):
            WebhookConfig.model_validate(_webhook("a", secret="   "))

    def test_model_level_error_does_not_leak_secret(self):
        """The confirmed leak: a model-level validator error printed a
        truncated dict repr, which broke the key name so redaction missed
        the secret."""
        bad = {"id": "a", "path": "/a", "secret": _LEAKY_SECRET}  # no template
        with pytest.raises(ValidationError) as excinfo:
            WebhookConfig.model_validate(bad)
        _assert_secret_absent(str(excinfo.value))
        with pytest.raises(ValidationError) as excinfo:
            TriggersSettings.model_validate({"webhooks": [bad]})
        _assert_secret_absent(str(excinfo.value))

    def test_isolated_parse_error_does_not_leak_secret(self):
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {
                "webhooks": [
                    {"id": "a", "path": "/a", "secret": _LEAKY_SECRET},
                    _webhook("b", secret=_LEAKY_SECRET, auth="bogus"),
                    _webhook("c", forward_headers={"Authorization": _LEAKY_SECRET}),
                ]
            }
        )
        assert len(parsed.invalid) == 2
        for item in parsed.invalid:
            _assert_secret_absent(item.error)

    def test_format_trigger_error_drops_input(self):
        from untether.triggers.settings import format_trigger_error

        class _Probe(TriggersSettings):
            model_config = ConfigDict(hide_input_in_errors=False)

        with pytest.raises(ValidationError) as excinfo:
            _Probe.model_validate(
                {"webhooks": [{"id": "a", "path": "/a", "secret": _LEAKY_SECRET}]}
            )
        assert "do-not-log-me" in str(excinfo.value)  # pydantic's repr leaks
        text = format_trigger_error(excinfo.value)
        _assert_secret_absent(text)
        assert "prompt_template is required" in text
        assert "\n" not in text

    def test_auth_uses_the_secret_value(self):
        from untether.triggers.auth import verify_auth

        w = WebhookConfig.model_validate(_webhook("a", secret=_LEAKY_SECRET))
        assert verify_auth(w, {"authorization": f"Bearer {_LEAKY_SECRET}"}, b"")
        assert not verify_auth(w, {"authorization": "Bearer nope"}, b"")


class TestShortWebhookSecret1117:
    def test_short_bearer_and_hmac_secrets_warn_but_load(self):
        from structlog.testing import capture_logs

        from untether.triggers.settings import warn_short_webhook_secrets

        settings = parse_trigger_config(
            {
                "webhooks": [
                    _webhook("short-bearer", secret=_LEAKY_SECRET[:10]),
                    _webhook("short-hmac", secret="abc", auth="hmac-sha256"),
                    _webhook("long", secret="y" * 32),
                    _webhook("open", auth="none", secret=None),
                ]
            }
        )
        assert len(settings.webhooks) == 4  # still accepted in 0.36.1
        with capture_logs() as logs:
            flagged = warn_short_webhook_secrets(settings)
        assert flagged == ["short-bearer", "short-hmac"]
        hits = [e for e in logs if e["event"] == "triggers.webhook.short_secret"]
        assert [e["webhook_id"] for e in hits] == ["short-bearer", "short-hmac"]
        assert all(e["log_level"] == "warning" for e in hits)
        assert all(e["min_length"] == 32 for e in hits)
        for entry in hits:
            _assert_secret_absent(str(entry))


class TestServerExposed1119:
    """#1119: ``[triggers.server] exposed`` and ``trusted_proxy_header``."""

    def test_defaults(self):
        s = parse_trigger_config({})
        assert s.server.exposed is False
        assert s.server.trusted_proxy_header is None

    def test_accepts_exposed_and_header(self):
        s = parse_trigger_config(
            {"server": {"exposed": True, "trusted_proxy_header": "CF-Connecting-IP"}}
        )
        assert s.server.exposed is True
        assert s.server.trusted_proxy_header == "CF-Connecting-IP"

    @pytest.mark.parametrize(
        "header", ["", "CF Connecting IP", "X-Real-IP:", "a" * 65, "X_Real_IP"]
    )
    def test_bad_header_name_fails_the_whole_block(self, header):
        with pytest.raises(ValidationError):
            parse_trigger_config(
                {
                    "server": {"exposed": True, "trusted_proxy_header": header},
                    "crons": [_cron("a")],
                }
            )

    def test_exposed_must_be_a_real_bool(self):
        with pytest.raises(ValidationError):
            parse_trigger_config({"server": {"exposed": "yes"}})


class TestCronScheduleValidation1144:
    """#1144: ``schedule`` is validated at parse time with the matcher's own
    grammar, so a bad one is skipped and reported like any other bad entry."""

    @pytest.mark.parametrize(
        ("schedule", "needle"),
        [
            ("99 99 * * *", "minute field: 99 is out of range (0–59)"),
            ("* *", "needs 5 fields"),
            ("*/0 * * * *", "minute field: step must be a whole number of 1 or more"),
            ("a b c d e", "minute field: 'a' isn't a number"),
            ("5-1 * * * *", "minute field: range 5-1 runs backwards"),
        ],
    )
    def test_cron_config_rejects_bad_schedule(self, schedule, needle):
        with pytest.raises(ValidationError) as excinfo:
            CronConfig(id="x", schedule=schedule, prompt="hi")
        assert needle in str(excinfo.value)

    @pytest.mark.parametrize(
        "schedule",
        [
            "0 3 * * 1-5",
            "*/15 * * * *",
            "0 0 1,15 * *",
            "* * * * *",
            "0 9 * * *",
            "0 0 1 1 *",
            "0 10 * * 7",
            "30 13 * * *",
        ],
    )
    def test_cron_config_accepts_good_schedule(self, schedule):
        assert CronConfig(id="x", schedule=schedule, prompt="hi").schedule == schedule

    def test_bad_schedule_is_isolated_and_reported(self):
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {
                "enabled": True,
                "crons": [
                    _cron("good"),
                    _cron("bad-sched", schedule="99 99 * * *"),
                    _cron("bad-count", schedule="* *"),
                    _cron("bad-step", schedule="*/0 * * * *"),
                    _cron("bad-token", schedule="a b c d e"),
                ],
            }
        )
        assert [c.id for c in parsed.settings.crons] == ["good"]
        assert [(i.kind, i.trigger_id) for i in parsed.invalid] == [
            ("cron", "bad-sched"),
            ("cron", "bad-count"),
            ("cron", "bad-step"),
            ("cron", "bad-token"),
        ]
        first = parsed.invalid[0].error
        assert first.startswith("schedule:")
        assert "minute field: 99 is out of range (0–59)" in first

    def test_bad_schedule_appears_in_telegram_notice(self):
        from untether.config_reload_notification import (
            format_invalid_triggers_notice,
        )
        from untether.triggers.settings import parse_trigger_config_isolated

        parsed = parse_trigger_config_isolated(
            {"crons": [_cron("good"), _cron("it7-bad-sched", schedule="99 99 * * *")]}
        )
        from untether.markdown import MarkdownParts
        from untether.telegram.render import prepare_telegram

        notice = format_invalid_triggers_notice(parsed.invalid, phase="reload")
        assert notice.startswith("⚠️ Trigger config: 1 trigger skipped (invalid)")
        assert "• cron `it7-bad-sched`: schedule:" in notice
        # The notice is markdown with user text escaped (#1144): check what
        # Telegram shows.
        rendered, _entities = prepare_telegram(MarkdownParts(header=notice))
        assert "'99 99 * * *'" in rendered
        assert "minute field: 99 is out of range (0–59)" in rendered

    def test_bad_schedule_logs_trigger_invalid(self):
        from structlog.testing import capture_logs

        from untether.triggers.settings import (
            log_invalid_triggers,
            parse_trigger_config_isolated,
        )

        parsed = parse_trigger_config_isolated(
            {"crons": [_cron("bad-sched", schedule="a b c d e")]}
        )
        with capture_logs() as logs:
            log_invalid_triggers(parsed.invalid, phase="reload")
        hits = [e for e in logs if e["event"] == "triggers.trigger_invalid"]
        assert len(hits) == 1
        assert hits[0]["trigger_id"] == "bad-sched"
        assert hits[0]["kind"] == "cron"
        assert "minute field: 'a' isn't a number" in hits[0]["error"]
