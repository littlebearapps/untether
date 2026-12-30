"""Tests for engine-gated commands: /usage and /planmode.

These commands must check the current engine and either refuse or adjust
behaviour for engines that don't support the feature.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.telegram_fakes import _make_router
from untether.config import ProjectConfig, ProjectsConfig
from untether.runners.mock import MockRunner
from untether.telegram.commands._resolve_engine import resolve_effective_engine
from untether.telegram.commands.planmode import PlanModeCommand
from untether.telegram.commands.usage import UsageCommand
from untether.transport_runtime import TransportRuntime


@dataclass
class FakeMessage:
    channel_id: int = 100
    message_id: int = 1
    sender_id: int | None = None


@dataclass
class FakeRunContext:
    project: str | None = "test"


class FakeTransportRuntime:
    def __init__(
        self,
        *,
        default_engine: str = "claude",
        project_engine: str | None = None,
        runner: object | None = None,
        available: bool = True,
    ):
        self._default_engine = default_engine
        self._project_engine = project_engine
        self._runner = runner
        self._available = available

    def resolve_runner(self, *, resume_token: object, engine_override: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            engine=engine_override,
            runner=self._runner,
            available=self._available,
            issue=None if self._available else "agy not found on PATH <here>",
        )

    @property
    def default_engine(self) -> str:
        return self._default_engine

    def default_context_for_chat(
        self, chat_id: int | str | None
    ) -> FakeRunContext | None:
        return FakeRunContext()

    def project_default_engine(self, context: FakeRunContext | None) -> str | None:
        return self._project_engine

    def resolve_message(self, *, ambient_context=None, **_: object):
        from types import SimpleNamespace

        context = ambient_context or self.default_context_for_chat(None)
        return SimpleNamespace(context=context)


@dataclass
class FakeCommandContext:
    command: str = ""
    text: str = ""
    args_text: str = ""
    args: tuple[str, ...] = ()
    message: FakeMessage | None = None
    reply_to: FakeMessage | None = None
    reply_text: str | None = None
    config_path: Path | None = None
    plugin_config: dict = None  # type: ignore[assignment]
    runtime: FakeTransportRuntime | None = None
    executor: object = None
    default_engine_override: str | None = None
    ambient_context: FakeRunContext | None = None

    def __post_init__(self):
        if self.message is None:
            self.message = FakeMessage()
        if self.plugin_config is None:
            self.plugin_config = {}
        if self.runtime is None:
            self.runtime = FakeTransportRuntime()


# ---------------------------------------------------------------------------
# _resolve_engine helper
# ---------------------------------------------------------------------------


class TestResolveEffectiveEngine:
    @pytest.mark.anyio
    async def test_returns_global_default_when_no_overrides(self):
        ctx = FakeCommandContext(runtime=FakeTransportRuntime(default_engine="codex"))
        result = await resolve_effective_engine(ctx)  # type: ignore[arg-type]
        assert result == "codex"

    @pytest.mark.anyio
    async def test_returns_project_default_over_global(self):
        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(
                default_engine="claude", project_engine="codex"
            )
        )
        result = await resolve_effective_engine(ctx)  # type: ignore[arg-type]
        assert result == "codex"

    @pytest.mark.anyio
    async def test_1296_the_topics_own_engine_and_context_come_first(
        self, tmp_path: Path
    ):
        """``/agent set`` in a topic, and ``/ctx set`` in a topic or a chat, decide
        what the next prompt runs with; so also what /planmode changes."""

        class Runtime(FakeTransportRuntime):
            def project_default_engine(self, context):
                return {"test": "claude", "bound": "codex"}.get(context.project)

        async def engine(**kwargs):
            ctx = FakeCommandContext(runtime=Runtime(), **kwargs)
            return await resolve_effective_engine(ctx)  # type: ignore[arg-type]

        bound = FakeRunContext("bound")
        assert await engine() == "claude"
        assert await engine(ambient_context=bound) == "codex"
        assert await engine(ambient_context=FakeRunContext("other")) == "claude"
        assert await engine(default_engine_override="pi", ambient_context=bound) == "pi"

        # A chat of no project runs in ``default_project``, and so on its engine.
        ctx = FakeCommandContext(config_path=tmp_path / "untether.toml")
        project = ProjectConfig("p", tmp_path, Path(".w"), default_engine="codex")
        ctx.runtime = TransportRuntime(  # type: ignore[assignment]
            router=_make_router(MockRunner(engine="claude")),
            projects=ProjectsConfig({"p": project}, "p"),
        )
        assert await resolve_effective_engine(ctx) == "codex"  # type: ignore[arg-type]
        for args, project in (("on", "bound"), ("off", "test")):
            ctx = FakeCommandContext(
                runtime=Runtime(),
                args_text=args,
                config_path=tmp_path / "untether.toml",
                default_engine_override="antigravity",
                ambient_context=FakeRunContext(project),
            )
            result = await PlanModeCommand().handle(ctx)  # type: ignore[arg-type]
            assert result is not None and "--permission-mode" not in result.text


# ---------------------------------------------------------------------------
# /usage engine gate
# ---------------------------------------------------------------------------


class TestUsageEngineGate:
    @pytest.mark.anyio
    async def test_usage_for_codex_without_a_codex_runner(self):
        """#966: Codex has its own /usage reply now; with no Codex runner on
        the host it says so (no quota read, never Claude's fetch)."""
        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="codex"),
        )
        cmd = UsageCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert result.text.startswith("📊 <b>Codex usage</b>")
        assert "Codex CLI isn't available on this host" in result.text
        assert "No completed codex run in this chat" in result.text

    @pytest.mark.anyio
    async def test_usage_blocked_for_pi(self):
        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="pi"),
        )
        cmd = UsageCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "not available" in result.text.lower()
        assert "pi" in result.text.lower()

    @pytest.mark.anyio
    async def test_usage_blocked_for_opencode(self):
        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="opencode"),
        )
        cmd = UsageCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "not available" in result.text.lower()

    @pytest.mark.anyio
    async def test_usage_allowed_for_claude_attempts_fetch(self):
        """For Claude, /usage should attempt the actual fetch (may fail without
        credentials in test env, but shouldn't be blocked by engine gate)."""
        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="claude"),
        )
        cmd = UsageCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        # Should get past the engine gate — either shows data or credential error
        assert "not available" not in result.text.lower()


# ---------------------------------------------------------------------------
# /usage for non-subscription engines (#417)
# ---------------------------------------------------------------------------


@pytest.fixture
def export_history(monkeypatch: pytest.MonkeyPatch) -> dict:
    from untether.telegram.commands import export as export_mod

    history: dict = {}
    monkeypatch.setattr(export_mod, "_SESSION_HISTORY", history)
    return history


def _seed_session(
    session_id: str, engine: str, usage: dict | None, *, channel_id: int = 100
) -> None:
    from untether.telegram.commands.export import (
        record_session_event,
        record_session_usage,
    )

    record_session_event(
        session_id, {"type": "started", "engine": engine}, channel_id=channel_id
    )
    if usage is not None:
        record_session_usage(session_id, usage, channel_id=channel_id)


async def _usage_reply(
    engine: str, args: str = "", *, runner: object | None = None, **runtime_kw
) -> str:
    ctx = FakeCommandContext(
        args_text=args,
        runtime=FakeTransportRuntime(
            default_engine=engine, runner=runner, **runtime_kw
        ),
    )
    result = await UsageCommand().handle(ctx)  # type: ignore[arg-type]
    assert result is not None
    assert result.parse_mode == "HTML"
    return result.text


def _codex_totals(inp: int, out: int, cached: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
    }


class TestUsageNonClaudeTokens:
    @pytest.mark.anyio
    async def test_usage_codex_shows_last_session_tokens(self, export_history):
        from untether.session_costs import get_session_cost_ledger

        sid = "019dc356-aaaa-bbbb"
        _seed_session(sid, "codex", _codex_totals(167508, 1583))
        ledger = get_session_cost_ledger()
        ledger.record_tokens(
            "codex",
            sid,
            _codex_totals(155000, 1200),
            scope="thread_cumulative",
            resumed=False,
        )
        ledger.record_tokens(
            "codex",
            sid,
            _codex_totals(167508, 1583),
            scope="thread_cumulative",
            resumed=True,
        )
        text = await _usage_reply("codex")
        assert text.startswith("📊 <b>Codex usage</b>")
        assert "<b>Last session in this chat</b>" in text
        assert "Session total:" in text
        assert "168k in" in text
        assert "2 runs" in text
        assert "Last run:" in text
        assert "13k in" in text
        assert "/export" in text
        assert "Usage tracking is not available" not in text

    @pytest.mark.anyio
    async def test_usage_codex_falls_back_to_export_usage(self, export_history):
        _seed_session("sid-fallback", "codex", _codex_totals(50000, 900, 20000))
        text = await _usage_reply("codex")
        assert "<b>Session total:</b> 50k in (20k cached) · 900 out" in text
        assert "Last run:" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["codex", "antigravity"])
    async def test_usage_non_claude_never_fetches_claude_usage(
        self, export_history, monkeypatch, engine
    ):
        from untether.telegram.commands import usage as usage_mod
        from untether.utils import antigravity_quota

        async def boom() -> None:
            raise AssertionError(f"fetch_claude_usage must not run for {engine}")

        async def no_quota(runner, command, **kwargs):
            raise antigravity_quota.AgySlashError("timeout")

        monkeypatch.setattr(usage_mod, "fetch_claude_usage", boom)
        monkeypatch.setattr(antigravity_quota, "run_agy_slash", no_quota)
        _seed_session("sid-x", engine, _codex_totals(10, 1))
        text = await _usage_reply(engine, args="debug", runner=_agy_runner())
        assert "Session total:" in text

    @pytest.mark.anyio
    async def test_usage_opencode_shows_cost_and_tokens(self, export_history):
        from untether.session_costs import get_session_cost_ledger

        sid = "ses_oc"
        _seed_session(
            sid,
            "opencode",
            {
                "total_cost_usd": 0.0123,
                "usage": {"input_tokens": 2000, "output_tokens": 100},
            },
        )
        ledger = get_session_cost_ledger()
        for inp, out in ((5000, 300), (2000, 100)):
            ledger.record_tokens(
                "opencode",
                sid,
                {"input_tokens": inp, "output_tokens": out},
                scope="per_run",
                resumed=True,
            )
        text = await _usage_reply("opencode")
        assert "2 runs" in text
        assert "<b>Session total:</b> 7k in · 400 out" in text
        assert "Last run cost:</b> $0.0123" in text

    @pytest.mark.anyio
    async def test_usage_opencode_cache_read_is_additive(self, export_history):
        from untether.session_costs import get_session_cost_ledger

        _seed_session("ses_cr", "opencode", None)
        get_session_cost_ledger().record_tokens(
            "opencode",
            "ses_cr",
            {"input_tokens": 22443, "cache_read_tokens": 21415, "output_tokens": 118},
            scope="per_run",
            resumed=False,
        )
        text = await _usage_reply("opencode")
        assert "22k in + 21k cache read" in text
        assert "(21k cache read)" not in text

        _seed_session("sid-cx", "codex", _codex_totals(22443, 118, cached=21415))
        text = await _usage_reply("codex")
        assert "22k in (21k cached)" in text

    @pytest.mark.anyio
    async def test_usage_ignores_other_engine_sessions(self, export_history):
        _seed_session("claude-sess", "claude", {"total_cost_usd": 1.0})
        text = await _usage_reply("pi")
        assert "not available" in text
        assert "no completed pi run" in text
        # Codex's own reply (#966) ignores them too.
        assert "No completed codex run" in await _usage_reply("codex")

    @pytest.mark.anyio
    async def test_usage_html_escapes_session_id(self, export_history):
        _seed_session("<b>x</b>", "codex", _codex_totals(10, 1))
        text = await _usage_reply("codex")
        assert "&lt;b&gt;x&lt;/b&gt;" in text
        assert "<code><b>" not in text

    @pytest.mark.anyio
    async def test_usage_and_export_agree_for_codex(self, export_history):
        """The issue's ask: /usage's session total equals /export's header."""
        import re

        from untether.session_costs import get_session_cost_ledger
        from untether.telegram.commands.export import (
            _format_export_markdown,
            latest_session_for_chat,
        )

        sid = "sid-agree"
        _seed_session(sid, "codex", _codex_totals(167508, 1583))
        ledger = get_session_cost_ledger()
        ledger.record_tokens(
            "codex",
            sid,
            _codex_totals(155000, 1200),
            scope="thread_cumulative",
            resumed=False,
        )
        ledger.record_tokens(
            "codex",
            sid,
            _codex_totals(167508, 1583),
            scope="thread_cumulative",
            resumed=True,
        )
        sess = latest_session_for_chat(100, engine="codex")
        assert sess is not None
        md = _format_export_markdown(sid, sess.events, sess.usage)
        m = re.search(r"(\d+) in / (\d+) out tokens", md)
        assert m is not None
        tokens = ledger.session_tokens("codex", sid)
        assert tokens is not None
        assert int(m.group(1)) == tokens.totals["input_tokens"]
        assert int(m.group(2)) == tokens.totals["output_tokens"]

    @pytest.mark.anyio
    async def test_usage_baseline_unknown_label(self, export_history):
        from untether.session_costs import get_session_cost_ledger

        _seed_session("sid-cli", "codex", _codex_totals(90000, 800))
        get_session_cost_ledger().record_tokens(
            "codex",
            "sid-cli",
            _codex_totals(90000, 800),
            scope="thread_cumulative",
            resumed=True,
        )
        text = await _usage_reply("codex")
        assert "includes earlier runs outside Untether" in text

    @pytest.mark.anyio
    async def test_usage_after_cancelled_first_run_and_codex_limits_text(
        self, export_history
    ):
        """#1370: a session Untether started whose first run was cancelled
        before reporting usage isn't "outside Untether"; and the limits line
        no longer blames exec mode on app-server."""
        from untether.session_costs import get_session_cost_ledger

        _seed_session("sid-cancel", "codex", _codex_totals(90000, 800))
        ledger = get_session_cost_ledger()
        ledger.note_new_session("codex", "sid-cancel")
        ledger.record_tokens(
            "codex",
            "sid-cancel",
            _codex_totals(90000, 800),
            scope="thread_cumulative",
            resumed=True,
        )
        text = await _usage_reply("codex")
        assert "outside Untether" not in text
        assert "includes an earlier run that ended before reporting usage" in text
        assert "its exec mode" not in text
        # #966 replaced the #1370 "doesn't read app-server's yet" line.
        assert "doesn't read app-server's yet" not in text


# ---------------------------------------------------------------------------
# /planmode engine gate
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# /usage for Antigravity: on-demand agy quota + the #417 session block (#558)
# ---------------------------------------------------------------------------

_AGY_FIXTURES = Path(__file__).parent / "fixtures" / "antigravity"


def _agy_usage_data() -> dict:
    import json

    first = (_AGY_FIXTURES / "usage.script").read_text().splitlines()[0]
    return json.loads(first[4:])["command"]["data"]


def _agy_credits_data() -> dict:
    import json

    first = (_AGY_FIXTURES / "credits.script").read_text().splitlines()[0]
    return json.loads(first[4:])["command"]["data"]


def _agy_runner(cmd: str = "/opt/agy/bin/agy"):
    from untether.runners.antigravity import AntigravityRunner

    return AntigravityRunner(antigravity_cmd=cmd)


@pytest.fixture
def agy_slash(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from untether.utils import antigravity_quota

    calls: list[str] = []

    async def fake(runner, command, **kwargs):
        calls.append(command)
        if command == "/credits":
            return _agy_credits_data()
        return _agy_usage_data()

    monkeypatch.setattr(antigravity_quota, "run_agy_slash", fake)
    return calls


class TestUsageAntigravity:
    @pytest.mark.anyio
    async def test_usage_antigravity_shows_quota_and_session_tokens(
        self, export_history, agy_slash
    ):
        from untether.session_costs import get_session_cost_ledger

        sid = "b66a64cf-dd95-4344-9df6-25d35539e10f"
        _seed_session(sid, "antigravity", {"input_tokens": 27495, "output_tokens": 89})
        ledger = get_session_cost_ledger()
        for inp, out, resumed in ((13604, 40, False), (27495, 89, True)):
            ledger.record_tokens(
                "antigravity",
                sid,
                {"input_tokens": inp, "output_tokens": out},
                scope="thread_cumulative",
                resumed=resumed,
            )
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert text.startswith("📊 <b>Antigravity quota</b>")
        assert "<b>Gemini Models</b>" in text
        assert "<b>Claude and GPT models</b>" in text
        assert "• 5-hour: " in text and "• Weekly: " in text
        assert "<i>From agy /usage (no quota spent).</i>" in text
        assert "Session total:" in text and "2 runs" in text
        assert "Last run:" in text and "14k in" in text
        assert "Quota and plan limits are not available" not in text
        # #979: the AI-credits line sits under the quota groups
        assert "AI credits: 2,500 remaining" in text
        assert text.index("AI credits:") > text.index("Claude and GPT models")
        assert text.index("AI credits:") < text.index("From agy /usage")
        # a second /usage inside 60 s is served from the caches
        await _usage_reply("antigravity", runner=_agy_runner())
        assert agy_slash == ["/usage", "/credits"]

    @pytest.mark.anyio
    async def test_usage_antigravity_credits_line(self, export_history, agy_slash):
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert (
            "AI credits: 2,500 remaining · "
            '<a href="https://antigravity.google/g1-upgrade">get more</a>'
        ) in text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (
                lambda q: q.AgySlashError("timeout"),
                "AI credits: couldn't read (timeout).",
            ),
            (
                # #1195: never the internal kind.
                lambda q: q.AgySlashError("prespawn_blocked"),
                "AI credits: couldn't read (the host is short of memory or at"
                " its run limit right now; try /usage again in a minute).",
            ),
            (
                lambda q: RuntimeError("secret <path> /home/nathan/token"),
                "AI credits: couldn't read (unexpected error).",
            ),
            (lambda q: {"remaining_credits": "<b>lots</b>"}, None),
            (lambda q: q.AntigravityNotSignedIn(), None),
        ],
    )
    async def test_usage_antigravity_credits_failure_is_one_line(
        self, export_history, monkeypatch, failure, expected
    ):
        """A failed credits read is one escaped line (or none), never a
        failed /usage: the quota groups still show."""
        from untether.utils import antigravity_quota

        async def fake(runner, command, **kwargs):
            if command != "/credits":
                return _agy_usage_data()
            outcome = failure(antigravity_quota)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(antigravity_quota, "run_agy_slash", fake)
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert "<b>Gemini Models</b>" in text
        assert "<i>From agy /usage (no quota spent).</i>" in text
        credit_lines = [ln for ln in text.splitlines() if "AI credits" in ln]
        assert credit_lines == ([expected] if expected else [])
        assert "/home/nathan" not in text and "<path>" not in text
        assert "<b>lots</b>" not in text

    @pytest.mark.anyio
    async def test_usage_antigravity_no_credits_probe_when_quota_fails(
        self, export_history, monkeypatch
    ):
        from untether.utils import antigravity_quota

        calls: list[str] = []

        async def fake(runner, command, **kwargs):
            calls.append(command)
            raise antigravity_quota.AgySlashError("timeout")

        monkeypatch.setattr(antigravity_quota, "run_agy_slash", fake)
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert "AI credits" not in text
        assert calls == ["/usage"]

    @pytest.mark.anyio
    async def test_usage_antigravity_without_a_session(self, export_history, agy_slash):
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert "<b>Gemini Models</b>" in text
        assert "No completed antigravity run in this chat" in text

    @pytest.mark.anyio
    async def test_usage_antigravity_debug_escaped(
        self, export_history, agy_slash, monkeypatch
    ):
        from untether.telegram import backend

        async def version(cmd: str) -> str:
            assert cmd == "/opt/a<b>&c/agy"
            return "1.3.2 <beta>"

        monkeypatch.setattr(backend, "_cli_version", version)
        text = await _usage_reply(
            "antigravity", args="debug", runner=_agy_runner("/opt/a<b>&c/agy")
        )
        assert "<b>🔧 debug</b>" in text
        assert "<code>/opt/a&lt;b&gt;&amp;c/agy</code>" in text
        assert "1.3.2 &lt;beta&gt;" in text
        assert "cache:" in text and "last error: none" in text
        assert "<beta>" not in text and "a<b>" not in text

    @pytest.mark.anyio
    async def test_usage_antigravity_not_signed_in_message(
        self, export_history, monkeypatch
    ):
        import html as html_mod

        from untether.runners.antigravity import AUTH_TEXT
        from untether.utils import antigravity_quota

        async def unauth(runner, command, **kwargs):
            raise antigravity_quota.AntigravityNotSignedIn()

        monkeypatch.setattr(antigravity_quota, "run_agy_slash", unauth)
        _seed_session("sid-agy", "antigravity", {"input_tokens": 5, "output_tokens": 1})
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert html_mod.escape(AUTH_TEXT) in text
        assert "Session total:" in text  # the session block still shows

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("exc_factory", "expected", "absent"),
        [
            (
                lambda q: q.AgySlashError("timeout"),
                "agy didn't answer /usage within 15 s",
                None,
            ),
            (
                lambda q: RuntimeError("secret <path> /home/nathan/token"),
                "(unexpected error)",
                "/home/nathan",
            ),
            (
                lambda q: q.AgySlashError("unparseable", "rc=1 https://x.example/?c=1"),
                "(unparseable)",
                "x.example",
            ),
        ],
    )
    async def test_usage_antigravity_errors_render_kind_only(
        self, export_history, monkeypatch, exc_factory, expected, absent
    ):
        from untether.utils import antigravity_quota

        async def failing(runner, command, **kwargs):
            raise exc_factory(antigravity_quota)

        monkeypatch.setattr(antigravity_quota, "run_agy_slash", failing)
        text = await _usage_reply("antigravity", runner=_agy_runner())
        assert expected in text
        if absent:
            assert absent not in text
        assert "<path>" not in text

    @pytest.mark.anyio
    async def test_usage_antigravity_unavailable_engine(
        self, export_history, agy_slash
    ):
        text = await _usage_reply("antigravity", runner=None, available=False)
        assert "isn't available" in text
        assert "&lt;here&gt;" in text
        assert agy_slash == []

    def test_antigravity_in_subscription_usage_engines(self):
        from untether.runner_bridge import SUBSCRIPTION_FOOTERS
        from untether.telegram.engine_overrides import (
            SUBSCRIPTION_USAGE_SUPPORTED_ENGINES,
        )

        # #979: the /config subscription-footer toggle shows for agy now
        # that the footer dispatch has an entry for it — one never without
        # the other.
        # #966: Codex too (both transports).
        assert {
            "claude",
            "antigravity",
            "codex",
        } == SUBSCRIPTION_USAGE_SUPPORTED_ENGINES
        assert set(SUBSCRIPTION_FOOTERS) == SUBSCRIPTION_USAGE_SUPPORTED_ENGINES


class TestPlanModeEngineGate:
    @pytest.mark.anyio
    async def test_planmode_blocked_for_codex_on_exec(self):
        """#965: Codex plan mode is app-server only; exec gets the fix."""
        ctx = FakeCommandContext(
            args_text="on",
            config_path=Path("/tmp/fake.toml"),
            runtime=FakeTransportRuntime(default_engine="codex"),
        )
        cmd = PlanModeCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "plan mode needs the app-server transport" in result.text.lower()

    @pytest.mark.anyio
    async def test_planmode_blocked_for_codex_with_config_hint(self):
        ctx = FakeCommandContext(
            args_text="on",
            config_path=Path("/tmp/fake.toml"),
            runtime=FakeTransportRuntime(default_engine="codex"),
        )
        cmd = PlanModeCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "approval policy" in result.text.lower()

    @pytest.mark.anyio
    async def test_planmode_blocked_for_gemini_with_config_hint(self):
        ctx = FakeCommandContext(
            args_text="on",
            config_path=Path("/tmp/fake.toml"),
            runtime=FakeTransportRuntime(default_engine="gemini"),
        )
        cmd = PlanModeCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "approval policy" in result.text.lower()

    @pytest.mark.anyio
    async def test_planmode_on_for_antigravity_stores_plan_first(self, tmp_path):
        """#981: /planmode works for Antigravity (Plan first), it is no
        longer blocked with a /config hint."""
        ctx = FakeCommandContext(
            args_text="on",
            config_path=tmp_path / "untether.toml",
            runtime=FakeTransportRuntime(default_engine="antigravity"),
        )
        result = await PlanModeCommand().handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "only available for claude" not in result.text.lower()
        assert "<b>plan first</b>" in result.text
        assert "approval policy" not in result.text.lower()

    @pytest.mark.anyio
    async def test_planmode_blocked_for_pi(self):
        ctx = FakeCommandContext(
            args_text="on",
            config_path=Path("/tmp/fake.toml"),
            runtime=FakeTransportRuntime(default_engine="pi"),
        )
        cmd = PlanModeCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "only available for claude" in result.text.lower()
        # Pi doesn't have approval policy either, so no hint
        assert "approval policy" not in result.text.lower()

    @pytest.mark.anyio
    async def test_planmode_blocked_for_project_engine_codex(self):
        """Even if global default is claude, a project's Codex on exec blocks."""
        ctx = FakeCommandContext(
            args_text="on",
            config_path=Path("/tmp/fake.toml"),
            runtime=FakeTransportRuntime(
                default_engine="claude", project_engine="codex"
            ),
        )
        cmd = PlanModeCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "app-server transport" in result.text.lower()


class TestUsageDebugMode:
    """#410: ``/usage debug`` appends a debug section with cache + token info."""

    @pytest.mark.anyio
    async def test_debug_section_appended_on_success(self, monkeypatch):
        from untether.telegram.commands.usage import UsageCommand
        from untether.utils import usage_cache

        usage_cache.reset_cache()

        async def _fake_fetch(*a, **kw):
            return {
                "five_hour": {
                    "utilization": 12.0,
                    "resets_at": "2030-01-01T00:00:00+00:00",
                },
                "seven_day": {
                    "utilization": 4.0,
                    "resets_at": "2030-01-08T00:00:00+00:00",
                },
            }

        monkeypatch.setattr(
            "untether.telegram.commands.usage.fetch_claude_usage", _fake_fetch
        )
        monkeypatch.setattr(
            "untether.telegram.commands.usage._read_token_expiry_ms",
            lambda: 9_999_999_999_000,  # year 2286 — never expired
        )

        ctx = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="claude"),
            args_text="debug",
        )
        cmd = UsageCommand()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "debug" in result.text.lower()
        assert "OAuth token" in result.text
        assert "schema mismatches" in result.text
        # Default /usage (no args) should NOT include the debug block.
        ctx_plain = FakeCommandContext(
            runtime=FakeTransportRuntime(default_engine="claude"),
            args_text="",
        )
        result_plain = await cmd.handle(ctx_plain)  # type: ignore[arg-type]
        assert result_plain is not None
        assert "🔧 debug" not in result_plain.text
