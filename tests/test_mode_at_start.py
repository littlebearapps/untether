"""#1915: a stricter permission mode set while a run is still starting (its card,
memory, the engine's own checks) applies to it. Real runners, up to the launch."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

import untether.telegram.loop as telegram_loop
from tests import test_arrival_mode as _am
from tests.test_arrival_mode import CHAT, _Chat, _msg
from untether import arrival_mode, runner_bridge
from untether.model import CompletedEvent, ResumeToken
from untether.runner import PRESPAWN_BLOCKED_KEY, JsonlSubprocessRunner
from untether.runners import codex_app_server as gate
from untether.runners.antigravity import AntigravityRunner
from untether.runners.claude import DEFAULT_ALLOWED_TOOLS, ClaudeRunner
from untether.runners.codex import CodexRunner
from untether.runners.run_options import (
    EngineRunOptions,
    apply_run_options,
    get_run_options,
)
from untether.telegram import settings_barrier
from untether.telegram.chat_prefs import ChatPrefsStore
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import reset_run_channel_id, set_run_channel_id

pytestmark = pytest.mark.anyio

RUNNERS: dict[str, Callable[[], Any]] = {
    "claude": lambda: ClaudeRunner(
        claude_cmd="claude", allowed_tools=DEFAULT_ALLOWED_TOOLS
    ),
    "codex app-server": lambda: gate.CodexAppServerRunner(
        codex_cmd="codex", extra_args=[]
    ),
    "codex exec": lambda: CodexRunner(codex_cmd="codex", extra_args=[]),
    "antigravity": lambda: AntigravityRunner(antigravity_cmd="agy"),
}


async def _until(ready: Callable[[], Any]) -> None:
    with anyio.fail_after(8):
        while not ready():
            await anyio.sleep(0.01)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``chat(name)``; ``launched``: (mode, argv) of each engine launch, which
    then fails. Without ``ram.free`` the run is on hold for memory."""
    launched: list[tuple[str | None, list[str]]] = []
    ram = SimpleNamespace(free=True)

    @contextlib.asynccontextmanager
    async def launch(cmd: list[str], **_: Any) -> AsyncIterator[Any]:
        options = get_run_options()
        launched.append((options.permission_mode if options else None, cmd))
        raise RuntimeError("launched")
        yield

    def guard(self: Any, resume: ResumeToken | None) -> CompletedEvent | None:
        if ram.free:
            return None
        return CompletedEvent(
            engine=self.engine,
            ok=False,
            answer="",
            resume=resume,
            error="Insufficient RAM",
            usage={PRESPAWN_BLOCKED_KEY: "ram"},
        )

    async def supported(*_: Any) -> None:
        return None

    monkeypatch.setattr("untether.runner.manage_subprocess", launch)
    monkeypatch.setattr("untether.runners.claude.manage_subprocess", launch)
    monkeypatch.setattr(JsonlSubprocessRunner, "_check_prespawn_ram_guard", guard)
    monkeypatch.setattr(runner_bridge, "_RAM_HOLD_POLL_S", 0.01)
    monkeypatch.setattr(gate, "app_server_unsupported_event", supported)
    monkeypatch.setattr(gate, "knows_feature", lambda *_: False)
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setattr(TransportRuntime, "resolve_run_cwd", lambda *_: project)

    def chat(name: str) -> _Chat:
        monkeypatch.setattr(_am, "_Runner", lambda _engine: RUNNERS[name]())
        return _Chat(tmp_path, name.split()[0])

    async def drive(c: _Chat, script: Callable[[], AsyncIterator[Any]]) -> None:
        # ``capture_logs``: rendering the failed launch's traceback takes seconds.
        with anyio.fail_after(15), capture_logs():
            await telegram_loop.run_main_loop(c.cfg, lambda _cfg: script())

    return SimpleNamespace(
        chat=chat, drive=drive, launched=launched, ram=ram, patch=monkeypatch
    )


@pytest.mark.parametrize(
    ("name", "loose", "strict", "argv"),
    [
        ("claude", "acceptEdits", "plan", "--permission-mode plan"),
        ("claude", None, "plan", "--permission-mode plan"),
        ("codex app-server", None, "plan", "app-server"),
        ("codex exec", None, "safe", "read-only"),
        ("antigravity", None, "plan", "--mode=plan"),
        ("antigravity", "full", "workspace", "--mode=accept-edits"),
    ],
)
async def test_a_stricter_mode_while_the_run_waits_for_memory(
    start: Any, name: str, loose: str | None, strict: str, argv: str
) -> None:
    """The report: all three wrote their file 13 s after plan mode was saved."""
    c = start.chat(name)
    start.ram.free = False
    await c.set_mode(loose)

    async def script() -> AsyncIterator[Any]:
        yield _msg("create x.txt", 10)
        await _until(lambda: any("on hold" in t for t in c.shown()))
        await c.set_mode(strict)
        start.ram.free = True
        await _until(lambda: start.launched)

    await start.drive(c, script)
    ((mode, cmd),) = start.launched
    assert mode == strict
    assert argv in " ".join(cmd)
    assert "--dangerously-skip-permissions" not in cmd
    assert any(
        "the permission mode was changed while it waited" in t for t in c.shown()
    )


@pytest.mark.parametrize("name", ["claude", "antigravity"])
async def test_the_config_is_reloaded_while_the_run_waits(
    start: Any, name: str
) -> None:
    """The run keeps the runner it began with, whose default is looser than the
    new one's: compared with the new one, plan mode changed nothing."""
    c = start.chat(name)
    start.ram.free = False
    old, new = {
        "claude": (
            ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits"),
            ClaudeRunner(claude_cmd="claude", permission_mode="plan"),
        ),
        "antigravity": (
            AntigravityRunner(antigravity_cmd="agy", default_permission_mode="full"),
            AntigravityRunner(antigravity_cmd="agy", default_permission_mode="plan"),
        ),
    }[name]
    now = [old]

    def resolve(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(
            engine=old.engine, runner=now[0], available=True, issue=None
        )

    start.patch.setattr(TransportRuntime, "resolve_runner", resolve)

    async def script() -> AsyncIterator[Any]:
        yield _msg("create x.txt", 10)
        await _until(lambda: any("on hold" in t for t in c.shown()))
        now[0] = new
        await c.set_mode("plan")
        start.ram.free = True
        await _until(lambda: start.launched)

    await start.drive(c, script)
    ((mode, cmd),) = start.launched
    assert mode == "plan" and "plan" in " ".join(cmd)
    assert "--dangerously-skip-permissions" not in cmd


async def test_during_the_engines_own_checks(start: Any) -> None:
    """Antigravity's take seconds: they are done again for the new mode."""
    c = start.chat("antigravity")
    await c.set_mode("full")
    precheck, checked = AntigravityRunner._precheck, []

    async def switched(self: Any, resume: ResumeToken | None) -> Any:
        checked.append(self._effective_mode())
        await c.set_mode("plan")
        return await precheck(self, resume)

    start.patch.setattr(AntigravityRunner, "_precheck", switched)

    async def script() -> AsyncIterator[Any]:
        yield _msg("run touch x.txt", 10)
        await _until(lambda: start.launched)

    await start.drive(c, script)
    ((mode, cmd),) = start.launched
    assert checked == ["full", "plan"]
    assert mode == "plan" and "--mode=plan" in cmd


@pytest.mark.parametrize(
    ("before", "after", "runs_in"),
    [
        ("plan", "acceptEdits", "plan"),  # never looser
        ("acceptEdits", "auto", "acceptEdits"),
        ("plan-auto", "auto", "plan"),  # can't be compared
        ("acceptEdits", "acceptEdits", "acceptEdits"),
    ],
)
async def test_only_a_stricter_mode_counts(
    start: Any, before: str, after: str, runs_in: str
) -> None:
    c = start.chat("claude")
    await c.set_mode(before)
    send_card = runner_bridge.send_initial_progress

    async def switched(*args: Any, **kwargs: Any) -> Any:
        await c.set_mode(after)
        return await send_card(*args, **kwargs)

    start.patch.setattr(runner_bridge, "send_initial_progress", switched)

    async def script() -> AsyncIterator[Any]:
        yield _msg("go", 10)
        await _until(lambda: start.launched)

    await start.drive(c, script)
    assert [mode for mode, _ in start.launched] == [runs_in]


@pytest.mark.parametrize(
    ("command", "outcome", "runs_in"),
    [
        ("/planmode on", "saved", "plan"),
        ("/planmode on", "failed", "acceptEdits"),
        ("/planmode on", "stuck", "plan"),
        ("/planmode auto", "saved", "acceptEdits"),
        ("/planmode show", "stuck", "acceptEdits"),
        ("/model set opus", "stuck", "acceptEdits"),
    ],
)
async def test_a_switch_that_has_reached_the_bot_but_is_not_saved(
    start: Any, command: str, outcome: str, runs_in: str
) -> None:
    c = start.chat("claude")
    await c.set_mode("acceptEdits")
    send_card = runner_bridge.send_initial_progress
    sent, on_its_way, release = anyio.Event(), anyio.Event(), anyio.Event()

    async def after_the_command(*args: Any, **kwargs: Any) -> Any:
        sent.set()
        await on_its_way.wait()
        return await send_card(*args, **kwargs)

    start.patch.setattr(runner_bridge, "send_initial_progress", after_the_command)
    for method in ("set_engine_override", "get_engine_override"):
        original = getattr(ChatPrefsStore, method)

        async def slow(self: Any, *a: Any, _f: Any = original, **k: Any) -> Any:
            if isinstance(arrival_mode.SOURCE.get(), anyio.Event):
                on_its_way.set()
                await release.wait()
                if outcome == "failed":
                    raise OSError("disk full")
            return await _f(self, *a, **k)

        start.patch.setattr(ChatPrefsStore, method, slow)
    if outcome == "stuck":
        start.patch.setattr(settings_barrier, "WAIT_S", 0.05)

    async def script() -> AsyncIterator[Any]:
        yield _msg("create x.txt", 10)
        await sent.wait()
        yield _msg(command, 11)
        await on_its_way.wait()
        if outcome != "stuck":
            await anyio.sleep(0.05)
            if "on" in command.split():
                assert start.launched == []  # it waits for the change
            release.set()
        await _until(lambda: start.launched)
        release.set()

    await start.drive(c, script)
    assert [mode for mode, _ in start.launched] == [runs_in]
    assert not settings_barrier.mode_changing(CHAT)


async def test_known_from_the_moment_it_arrives(start: Any) -> None:
    """Routing `/planmode on` takes a moment, before it is dispatched."""
    c = start.chat("claude")
    known: list[bool] = []
    resolve = telegram_loop.resolve_engine_for_message

    async def looked(**kwargs: Any) -> Any:
        known.append(settings_barrier.mode_changing(CHAT))
        return await resolve(**kwargs)

    start.patch.setattr(telegram_loop, "resolve_engine_for_message", looked)
    is_self = telegram_loop.reply_is_from_self

    def replying(*args: Any) -> bool:
        known.append(settings_barrier.mode_changing(CHAT))
        return is_self(*args)

    start.patch.setattr(telegram_loop, "reply_is_from_self", replying)

    async def script() -> AsyncIterator[Any]:
        yield _msg("/planmode on", 10, reply_to_text="done")
        await _until(lambda: not settings_barrier.mode_changing(CHAT))
        yield _msg("/planmode show", 11)

    await start.drive(c, script)
    assert known == [True, True, False]


async def test_the_wait_covers_a_second_change_that_comes_meanwhile() -> None:
    first = settings_barrier.announce(CHAT, 5, "config", "pm:on")
    settled: list[bool] = []

    async def wait() -> None:
        settled.append(await settings_barrier.mode_settled(CHAT))

    async with anyio.create_task_group() as tg:
        tg.start_soon(wait)
        await anyio.sleep(0.01)
        second = settings_barrier.announce(CHAT, 5, "config", "pm:off")
        first()
        await anyio.sleep(0.01)
        assert settled == []
        second()
    assert settled == [True]


def test_a_running_process_takes_no_message_while_the_mode_changes() -> None:
    options = EngineRunOptions(model="m", permission_mode="acceptEdits")
    look = telegram_loop._unless_mode_changing
    for given in (options, None):
        assert look(CHAT, given) == given
    routed = settings_barrier.announce(CHAT, 5, "planmode", "on")
    changing = look(CHAT, options)
    assert changing is not None and changing != options and changing.model == "m"
    assert look(CHAT, None) not in (None, EngineRunOptions())
    routed()


@pytest.mark.parametrize(
    ("trigger", "now", "expected"),
    [
        ("webhook:w", "acceptEdits", None),  # it runs as default already (#1142)
        ("webhook:w", "plan", "plan"),
        ("cron:c", "acceptEdits", "acceptEdits"),
    ],
)
async def test_an_inherited_mode_never_gets_looser(
    start: Any, trigger: str, now: str, expected: str | None
) -> None:
    c = start.chat("claude")
    await c.set_mode(now)
    options = EngineRunOptions(
        permission_mode="bypassPermissions", unattended_trigger=trigger
    )
    seen: list[str | None] = []

    async def script() -> AsyncIterator[Any]:
        token = set_run_channel_id(CHAT)
        try:
            with apply_run_options(options):
                await arrival_mode.check_start("claude")
            seen.append(None)
        except arrival_mode.StricterMode as change:
            seen.append(change.options.permission_mode)
        finally:
            reset_run_channel_id(token)
        return
        yield

    await start.drive(c, script)
    assert seen == [expected]


async def test_own_modes_and_runs_without_a_chat_are_left_alone(start: Any) -> None:
    """A trigger's own mode, and the one an approved plan is carried out in."""
    c = start.chat("codex app-server")
    await c.set_mode("safe")
    own = EngineRunOptions(permission_mode="ask", trigger_permission_mode="ask")

    async def script() -> AsyncIterator[Any]:
        token = set_run_channel_id(CHAT)
        try:
            with apply_run_options(own):
                await arrival_mode.check_start("codex")
            for engine in ("pi", "gemini"):
                await arrival_mode.check_start(engine)
            with (
                apply_run_options(replace(own, trigger_permission_mode=None)),
                pytest.raises(arrival_mode.StricterMode) as stricter,
            ):
                await arrival_mode.check_start("codex")
            assert stricter.value.options == EngineRunOptions(permission_mode="safe")
        finally:
            reset_run_channel_id(token)
        await arrival_mode.check_start("codex")
        return
        yield

    await start.drive(c, script)


@pytest.mark.parametrize(
    ("command", "args", "changes"),
    [
        ("planmode", "on", True),
        ("planmode", "", True),
        ("planmode", "show", False),
        ("config", "pm:safe", True),
        ("config", "pm:clr", True),
        ("config", "pm", False),
        ("config", "", False),
        ("config", "md:clr", False),
        ("model", "set opus", False),
    ],
)
def test_which_commands_change_the_mode(command: str, args: str, changes: bool) -> None:
    routed = settings_barrier.announce(CHAT, 5, command, args)
    assert settings_barrier.mode_changing(CHAT) is changes
    assert not settings_barrier.mode_changing(CHAT + 1)
    routed()
    assert not settings_barrier.mode_changing(CHAT)
