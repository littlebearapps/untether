import hashlib
import inspect
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.telegram_fakes import FakeBot, FakeTransport
from tests.telegram_fakes import make_cfg as build_cfg
from untether.runners.mock import ScriptRunner
from untether.telegram.bridge import TelegramBridgeConfig


@pytest.fixture
def fake_transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def fake_bot() -> FakeBot:
    return FakeBot()


@pytest.fixture
def make_cfg() -> Callable[..., TelegramBridgeConfig]:
    def _factory(
        transport: FakeTransport, runner: ScriptRunner | None = None
    ) -> TelegramBridgeConfig:
        return build_cfg(transport, runner)

    return _factory


@pytest.fixture(autouse=True)
def _isolated_quarantine_store(tmp_path):
    """#631/#634: ``handle_message`` resolves the QuarantineStore singleton
    via ``get_quarantine_store()`` on every entry. Without this fixture, any
    of the ~220 unfixtured tests that reach ``handle_message`` would lazily
    materialise the real ``~/.untether/session_quarantine.json`` — and
    ``QuarantineStore.load()``'s prune-then-flush can silently REWRITE that
    production file from a pytest run once fleet markers exist and age past
    the 7-day prune window. Inject a fresh, isolated store for every test so
    the singleton never touches disk outside ``tmp_path``.

    Tests with their own local ``quarantine_store`` fixture (test_exec_
    bridge.py, test_loop_coverage.py, test_claude_runner.py) call
    ``set_quarantine_store(...)`` themselves within the test body / their
    own fixture; that call simply overrides this one for the duration of
    the test — fixture setup order (autouse fixtures of the same scope run
    before explicitly-requested ones) guarantees the local override always
    wins, and a redundant ``set_quarantine_store(None)`` in this fixture's
    teardown after a local fixture already reset it is harmless.
    """
    from untether.session_quarantine import QuarantineStore, set_quarantine_store

    store = QuarantineStore(path=tmp_path / "session_quarantine.json")
    set_quarantine_store(store)
    yield store
    set_quarantine_store(None)


@pytest.fixture(autouse=True)
def _isolated_session_cost_ledger():
    """#778: in-memory ledger per test so the bridge never reads or writes
    the real ``~/.untether/session_costs.json``."""
    from untether.session_costs import SessionCostLedger, set_session_cost_ledger

    ledger = SessionCostLedger(path=None)
    set_session_cost_ledger(ledger)
    yield ledger
    set_session_cost_ledger(None)


@pytest.fixture(autouse=True)
def _isolated_daily_cost() -> Iterator[None]:
    """#898: the daily cost total is module state persisted to
    ``daily_cost.json`` once ``init_daily_cost`` runs (startup, /health).
    Reset it per test so no test inherits another's total or file path."""
    import untether.cost_tracker as cost_tracker

    cost_tracker._daily_cost = ("", 0.0)
    cost_tracker._daily_cost_path = None
    yield
    cost_tracker._daily_cost = ("", 0.0)
    cost_tracker._daily_cost_path = None


@pytest.fixture(autouse=True)
def _no_plans_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1979: each test reads its own (absent) ``claude_plans.json``."""
    from untether.runners import claude

    monkeypatch.setattr(claude, "_PLANS_LEFT", None)


@pytest.fixture(autouse=True)
def _isolated_codex_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """#966/#846: the Codex read caches are module state, and the DEC-27
    warm-up would spawn an unexpected ``app-server`` from a fake ``codex``.
    Off and empty per test; ``tests/test_codex_reads.py`` turns it on."""
    from untether.runners import codex_app_server, codex_reads

    monkeypatch.setattr(codex_reads, "WARMUP_ENABLED", False)

    async def trusted(_runner: object, _cwd: str) -> None:
        """#1866: no read before a resume; ``test_codex_reads.py`` has them."""

    monkeypatch.setattr(codex_reads, "folder_problem", trusted)

    async def no_goal(_runner: object, _thread_id: str) -> None:
        """#1980: not asked after a stop; ``test_codex_goal_pause.py`` has it."""

    monkeypatch.setattr(codex_reads, "pause_goal", no_goal)
    for store in ("_UNTRUSTED_THREADS", "_RESTRICTED_THREADS"):
        monkeypatch.setattr(f"untether.runners.codex.{store}", {})
    # #964: build_runner sets the app-server steer flag; restore it per test.
    monkeypatch.setattr(codex_app_server, "APP_SERVER_ACTIVE", False)
    monkeypatch.setattr(codex_app_server, "SPAWN_EXTRA_ARGS", None)  # #1450
    # #1882: a fake ``codex`` has no ``features list``; tests/test_exec_runner.py does.
    monkeypatch.setattr(codex_app_server, "knows_feature", lambda _cmd, _name: False)
    from untether.antigravity import live as agy_live

    monkeypatch.setattr(agy_live, "SPAWN_SETTINGS", None)  # #1479
    codex_reads.reset_caches()
    yield
    codex_reads.reset_caches()
    codex_app_server._RUNS_BY_THREAD.clear()


@pytest.fixture(autouse=True)
def _isolated_claude_spawn_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1467: ``claude.build_runner`` records the settings a spawn uses; a
    test that builds one must not close another test's live sessions."""
    from untether.runners import claude
    from untether.telegram import budget_notice

    monkeypatch.setattr(claude, "SPAWN_SETTINGS", None)
    # #1694: a replayed `rejected` snapshot arms the module-level usage hold.
    monkeypatch.setattr(claude, "_USAGE_HOLD", {})
    monkeypatch.setattr(budget_notice, "_HOLD_NOTICED", set())


@pytest.fixture(autouse=True)
def _isolated_claude_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """#1953: ``/continue`` looks for the folder's newest conversation in Claude's
    home; an open Claude Code session in this repo would answer for it."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-home")))


@pytest.fixture(autouse=True)
def _clear_cancel_dedup() -> None:
    """#525: ``_RECENT_CANCELS`` is module-level state that persists across
    tests. Without an explicit clear, two tests using the same
    ``(chat_id, progress_message_id)`` pair within ~1 second wall-clock
    would have the second see a "duplicate" and silently drop the
    cancel — confusing for the test author.

    Auto-clearing per-test keeps the tests independent. The dedup
    behaviour itself is exercised by ``tests/test_cancel_dedup.py``.
    """
    from untether.arrival_mode import _AGED_OUT, _RECORDS, install_plan_auto_check
    from untether.interactive.questions import _ANSWERS, _ASKED_AT
    from untether.runner_bridge import _FOLLOWUP_ANCHORS
    from untether.telegram.commands.cancel import _LAST_STOP, _RECENT_CANCELS
    from untether.telegram.tap_guard import (
        _CARDS,
        _FIRST_SHOWN,
        _NOTICES,
        _RECENT_TAPS,
    )

    _RECENT_CANCELS.clear()
    _LAST_STOP.clear()  # #1935
    _FOLLOWUP_ANCHORS.clear()  # #1867
    _RECENT_TAPS.clear()  # #1738
    _CARDS.clear()
    _FIRST_SHOWN.clear()
    _NOTICES.clear()
    _ANSWERS.clear()
    _ASKED_AT.clear()
    _RECORDS.clear()  # #1869
    _AGED_OUT.clear()
    install_plan_auto_check(None)  # #1874
    yield
    _RECENT_CANCELS.clear()
    _RECENT_TAPS.clear()  # #1738
    _CARDS.clear()
    _FIRST_SHOWN.clear()
    _NOTICES.clear()
    _ANSWERS.clear()
    _ASKED_AT.clear()


@pytest.fixture(autouse=True)
def _clear_request_channel_bindings() -> Iterator[None]:
    """#388: ``_REQUEST_TO_CHANNEL`` binds request ids to chats. Tests reuse
    ids (``req-1``…) across files; a binding left by one test would make
    another test's tap from a different chat read ``channel_mismatch``."""
    from untether.interactive.registry import _REQUEST_TO_THREAD
    from untether.runners.claude import _REQUEST_TO_CHANNEL, _REQUEST_TO_ORIGINATOR

    _REQUEST_TO_CHANNEL.clear()
    _REQUEST_TO_ORIGINATOR.clear()
    _REQUEST_TO_THREAD.clear()
    yield
    _REQUEST_TO_CHANNEL.clear()
    _REQUEST_TO_ORIGINATOR.clear()
    _REQUEST_TO_THREAD.clear()


@pytest.fixture(autouse=True)
def _clear_session_owners() -> Iterator[None]:
    """#1591: the session → chat owner record is module state; tests reuse
    session ids across chats, and a steer checks it."""
    from untether.live_sessions import _SESSION_OWNER, _THREAD_SCOPED_CHATS

    _SESSION_OWNER.clear()
    _THREAD_SCOPED_CHATS.clear()
    yield
    _SESSION_OWNER.clear()
    _THREAD_SCOPED_CHATS.clear()


@pytest.fixture(autouse=True)
def _clear_budget_skip_notices() -> Iterator[None]:
    """#896: the once-a-day skip notice per (chat, trigger) is module state;
    tests reuse chat ids and trigger names across files."""
    from untether.telegram.budget_notice import _SKIP_NOTICED

    _SKIP_NOTICED.clear()
    yield
    _SKIP_NOTICED.clear()


# ---------------------------------------------------------------------------
# #808: host isolation — config file and live network
# ---------------------------------------------------------------------------

# Every module that binds ``HOME_CONFIG_PATH`` by name. The constant is frozen
# at import (``config.py``), so patching ``HOME`` does nothing; each binding
# has to be swapped. ``test_test_isolation.py`` re-greps ``src/`` and fails
# when a new binding appears that this tuple doesn't cover.
HOME_CONFIG_PATH_MODULES: tuple[str, ...] = (
    "untether.config",
    "untether.settings",
    "untether.api",
    "untether.cli",
    "untether.cli.config",
    "untether.telegram.onboarding",
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_NETWORK_DISABLED = "network disabled in unit tests (#808)"


def _real_host_config_path() -> Path:
    # Deliberately not ``HOME_CONFIG_PATH``: by the time teardown runs that
    # constant is patched, and it was frozen at import anyway.
    return Path(os.path.expanduser("~/.untether/untether.toml"))


def _config_fingerprint(path: Path) -> tuple[str, int] | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


@pytest.fixture(autouse=True, scope="session")
def _host_config_untouched() -> Iterator[None]:
    """#808: the real ``~/.untether/untether.toml`` is the staging config on
    lba-1. Fingerprint it before the session and fail the run if any test
    read-migrated or rewrote it. (A deliberate hand edit of the staging
    config mid-run would trip this too — rerun if so.)"""
    path = _real_host_config_path()
    before = _config_fingerprint(path)
    yield
    after = _config_fingerprint(path)
    assert after == before, (
        f"#808: the unit suite modified the host config {path} "
        f"(before={before}, after={after})"
    )


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """#808: point every path-less config loader at a per-test tmp path.

    ``load_settings_if_exists()`` (called from the bridge and the Claude
    runner on every run) resolves ``UNTETHER_CONFIG_PATH`` then
    ``HOME_CONFIG_PATH``, and ``migrate_config_file`` *writes*. Without this,
    a test run reads — and can rewrite — the host's staging config.

    The bindings are patched rather than the env var being set, because the
    env var is checked first: setting it here would override the tests that
    patch ``HOME_CONFIG_PATH`` themselves. Those tests' own patches, and any
    test that ``setenv``s ``UNTETHER_CONFIG_PATH``, still win (D-11).

    The tmp file is never created, so path-less loaders see "no config" and
    fall back to defaults.

    #506: the process-wide settings parse cache is cleared before and after
    every test, so no test can be served another test's parsed config.
    """
    import importlib

    from untether.settings import clear_settings_cache

    config_path = tmp_path / ".untether" / "untether.toml"
    monkeypatch.delenv("UNTETHER_CONFIG_PATH", raising=False)
    for name in HOME_CONFIG_PATH_MODULES:
        module = importlib.import_module(name)
        monkeypatch.setattr(module, "HOME_CONFIG_PATH", config_path)

    # The usage command reads OAuth credentials from ~/.claude; the path is
    # also bound as a default argument, so swap those defaults too.
    from untether.telegram.commands import usage

    real_creds = usage._DEFAULT_CREDENTIALS_PATH
    fake_creds = tmp_path / ".claude" / ".credentials.json"
    monkeypatch.setattr(usage, "_DEFAULT_CREDENTIALS_PATH", fake_creds)
    for obj in vars(usage).values():
        defaults = getattr(obj, "__defaults__", None)
        if inspect.isfunction(obj) and defaults and real_creds in defaults:
            monkeypatch.setattr(
                obj,
                "__defaults__",
                tuple(fake_creds if d == real_creds else d for d in defaults),
            )
    clear_settings_cache()
    yield config_path
    clear_settings_cache()


@pytest.fixture(autouse=True)
def _no_live_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """#808: block every non-loopback httpx request.

    A Claude final with the subscription-usage footer on (and ``/usage``)
    fetches ``https://api.anthropic.com/api/oauth/usage`` with the host's
    real OAuth token (and could 429 the live bots); before #1150 every
    Claude final did. Patching the real transports means
    ``httpx.MockTransport`` and loopback servers (trigger webhook tests) keep
    working; anything else raises ``httpx.ConnectError``, which the usage
    path already swallows. Opt out with ``@pytest.mark.allow_network``.

    The usage cache is module-level, so it is reset per test as well — a
    stale entry from one test must not answer the next test's fetch.
    """
    import httpx

    from untether.utils import usage_cache

    usage_cache.reset_cache()
    if request.node.get_closest_marker("allow_network") is None:
        real_sync = httpx.HTTPTransport.handle_request
        real_async = httpx.AsyncHTTPTransport.handle_async_request

        def _guarded_sync(self: httpx.HTTPTransport, req: httpx.Request):
            if req.url.host not in _LOOPBACK_HOSTS:
                raise httpx.ConnectError(_NETWORK_DISABLED, request=req)
            return real_sync(self, req)

        async def _guarded_async(self: httpx.AsyncHTTPTransport, req: httpx.Request):
            if req.url.host not in _LOOPBACK_HOSTS:
                raise httpx.ConnectError(_NETWORK_DISABLED, request=req)
            return await real_async(self, req)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _guarded_sync)
        monkeypatch.setattr(
            httpx.AsyncHTTPTransport, "handle_async_request", _guarded_async
        )
    yield
    usage_cache.reset_cache()


@pytest.fixture(autouse=True)
def _no_cli_help_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """#812: ``_build_args`` asks ``claude --help`` (once per binary) whether
    ``--include-hook-events`` exists. Unit tests must never spawn the host's
    real CLI for that, so the probe reports "unknown" (→ flag omitted, the
    pre-rc14 argv) unless a test stubs ``_probe_cli_help`` itself."""
    from untether.runners import claude as claude_runner

    monkeypatch.setattr(claude_runner, "_probe_cli_help", lambda path: None)
    claude_runner._HOOK_EVENTS_SUPPORT.clear()
    yield
    claude_runner._HOOK_EVENTS_SUPPORT.clear()


@pytest.fixture(autouse=True)
def _clear_cli_version_cache() -> Iterator[None]:
    """#951: /config → About caches each engine's ``--version`` per process;
    a probe cached by one test must not answer another test's stub."""
    from untether.telegram.backend import _CLI_VERSION_CACHE

    _CLI_VERSION_CACHE.clear()
    yield
    _CLI_VERSION_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_opencode_version_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """#970: ``OpenCodeRunner.run_impl`` asks ``opencode --version`` (once per
    binary) whether it's the unsupported 2.x CLI. Unit tests must never spawn
    the host's real CLI for that, so the probe reports "unknown" (→ the run
    is allowed) unless a test stubs ``_probe_opencode_version`` itself."""
    from untether.runners import opencode as opencode_runner

    monkeypatch.setattr(opencode_runner, "_probe_opencode_version", lambda path: None)
    opencode_runner._VERSION_CACHE.clear()
    opencode_runner.reset_models_cache()  # #512
    yield
    opencode_runner._VERSION_CACHE.clear()
    opencode_runner.reset_models_cache()


@pytest.fixture(autouse=True)
def _no_agy_version_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """#558/#976: ``AntigravityRunner.run_impl`` asks ``agy --version`` (once
    per binary) before every run. Unit tests must never spawn the host's real
    agy (lba-1 has one), so the probe reports "unknown" (→ the run is allowed)
    unless a test points it back at ``_run_agy_version`` with a fake agy."""
    from untether.runners import antigravity as antigravity_runner

    monkeypatch.setattr(antigravity_runner, "_probe_agy_version", lambda path: None)
    antigravity_runner._VERSION_CACHE.clear()
    # Phase 02: the cached `-p /config` check never asks the host's agy. It
    # reports a healthy host — agy's defaults, as `agy -p /config` prints
    # them — since #1044 made a failed check visible (a ⚠️ row; unattended
    # Workspace runs held). A test of the failure stubs its own. The
    # planted-config scan never looks at the host's real ~/.gemini/config.
    from untether.utils import antigravity_quota, antigravity_scan

    async def _default_config_probe(runner: object) -> object:
        return antigravity_quota.parse_agy_config({"toolPermission": "request-review"})

    monkeypatch.setattr(antigravity_quota, "_probe_agy_config", _default_config_probe)

    # Phase 05: the /config Effort page never asks the host's agy either.
    async def _no_effort_probe(runner: object, model: object) -> object:
        raise antigravity_quota.AgySlashError("stubbed_in_tests")

    monkeypatch.setattr(antigravity_quota, "_probe_model_efforts", _no_effort_probe)

    # #1472: nor does /compact's `-p /help` check (a failed check forwards
    # /compact as before; a test of the check stubs its own answer).
    async def _no_help_probe(runner: object) -> object:
        raise antigravity_quota.AgySlashError("stubbed_in_tests")

    monkeypatch.setattr(antigravity_quota, "_probe_headless_commands", _no_help_probe)
    antigravity_quota.clear_config_cache()
    antigravity_quota.reset_quota_cache()
    antigravity_quota.clear_effort_cache()
    antigravity_quota.clear_headless_cache()
    empty_config_dir = tmp_path_factory.mktemp("agy-user-config")
    monkeypatch.setattr(antigravity_scan, "user_config_dir", lambda: empty_config_dir)
    # #1039: /continue never reads the host's real last-conversations file.
    from untether.utils import antigravity_continue

    no_cache = empty_config_dir / "cache" / "last_conversations.json"
    monkeypatch.setattr(
        antigravity_continue, "last_conversations_path", lambda: no_cache
    )
    # #981: a Plan first result never reads the host's real plan artifacts,
    # and no plan card outlives its test.
    from untether.utils import antigravity_plan

    monkeypatch.setattr(
        antigravity_plan, "brain_root", lambda: empty_config_dir / "brain"
    )
    antigravity_plan._reset_for_tests()
    yield
    antigravity_plan._reset_for_tests()
    antigravity_runner._VERSION_CACHE.clear()
    antigravity_quota.clear_config_cache()
    antigravity_quota.reset_quota_cache()
    antigravity_quota.clear_effort_cache()
    antigravity_quota.clear_headless_cache()
