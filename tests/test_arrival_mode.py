"""#1869: a message that waits never runs in a looser permission mode than the
one it was sent in, and a stricter one set meanwhile still applies."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from untether import arrival_mode
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners.claude import DEFAULT_ALLOWED_TOOLS, ClaudeRunner
from untether.runners.mock import MockRunner
from untether.runners.run_options import (
    PERMISSION_MODE_STRICTNESS,
    VALID_PERMISSION_MODES_BY_ENGINE,
    EngineRunOptions,
    get_run_options,
    held_mode,
    real_permission_mode,
)
from untether.settings import TelegramTopicsSettings
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramIncomingMessage
from untether.transport_runtime import TransportRuntime

pytestmark = pytest.mark.anyio

CHAT = -100123


# --- the order ----------------------------------------------------------------


def _claude(**config: Any) -> ClaudeRunner:
    config.setdefault("allowed_tools", DEFAULT_ALLOWED_TOOLS)
    return ClaudeRunner(claude_cmd="claude", **config)


@pytest.mark.parametrize(
    ("engine", "was", "now", "expected"),
    [
        ("claude", "plan", "acceptEdits", "plan"),
        ("claude", "plan", None, "plan"),  # /planmode clear
        ("claude", "acceptEdits", "plan", "plan"),
        ("claude", "default", "plan-auto", "default"),
        ("claude", "plan-auto", "auto", "plan-auto"),
        ("claude", "auto", "plan-auto", "plan-auto"),
        ("claude", "manual", "default", "default"),
        # No mode, and dontAsk: Bash and edits run, unasked (the default
        # allowlist), so every mode but bypass is stricter.
        ("claude", None, "plan", "plan"),
        ("claude", None, "default", "default"),
        ("claude", None, "acceptEdits", "acceptEdits"),
        ("claude", "acceptEdits", None, "acceptEdits"),
        ("claude", None, "bypassPermissions", None),
        ("claude", "bypassPermissions", None, None),
        ("claude", "bypassPermissions", "dontAsk", "dontAsk"),
        ("claude", "dontAsk", "bypassPermissions", "dontAsk"),
        ("claude", "dontAsk", "default", "default"),
        ("claude", "dontAsk", None, None),
        ("codex", "plan", None, "plan"),
        ("codex", "plan", "safe", "safe"),
        ("codex", None, "ask", "ask"),
        ("codex", None, "review", "review"),
        ("codex", "ask", None, "ask"),
        ("codex", "ask", "review", "ask"),
        ("codex", "ask-writes", "plan-auto", "ask-writes"),
        ("codex", None, "auto", "auto"),
        ("antigravity", "plan", "workspace", "plan"),
        ("antigravity", "ask", "workspace", "ask"),
        ("antigravity", "workspace", "ask", "ask"),
        ("antigravity", None, "ask", "ask"),
        ("antigravity", None, "full", None),
        ("antigravity", "full", None, None),
        ("pi", None, None, None),
    ],
)
def test_the_stricter_of_the_two(
    engine: str, was: str | None, now: str | None, expected: str | None
) -> None:
    runner = _claude() if engine == "claude" else None
    assert held_mode(engine, was, now, runner) == expected


@pytest.mark.parametrize(
    ("config", "was", "now", "expected"),
    [
        # The engine's own mode is what "none set" means.
        ({"permission_mode": "plan"}, None, "acceptEdits", None),
        ({"permission_mode": "plan"}, "acceptEdits", None, None),
        ({"permission_mode": "acceptEdits"}, None, "default", "default"),
        # Reads only: nothing else runs, and nothing is asked.
        ({"allowed_tools": ["Read", "Grep"]}, "dontAsk", "default", "dontAsk"),
        ({"allowed_tools": ["Read", "Grep"]}, "acceptEdits", "dontAsk", "dontAsk"),
        ({"allowed_tools": ["Read", "Grep"]}, "dontAsk", "plan", "plan"),
        # A list of its own can't be ranked: the strictest, or the clear one.
        ({"allowed_tools": ["Write"]}, "dontAsk", "auto", "plan"),
        ({"allowed_tools": ["Write"]}, "default", "dontAsk", "plan"),
        ({"allowed_tools": ["Write"]}, "dontAsk", "bypassPermissions", "dontAsk"),
        ({"allowed_tools": ["Write"]}, "bypassPermissions", "dontAsk", "dontAsk"),
        ({"allowed_tools": ["Write"]}, "dontAsk", "plan", "plan"),
        ({"allowed_tools": ["Write"]}, None, "dontAsk", "dontAsk"),
        # Every mode runs without checks then.
        ({"dangerously_skip_permissions": True}, "acceptEdits", None, None),
    ],
)
def test_claudes_config_decides_what_a_mode_comes_down_to(
    config: dict[str, Any], was: str | None, now: str | None, expected: str | None
) -> None:
    assert held_mode("claude", was, now, _claude(**config)) == expected


def test_an_unknown_codex_mode_ranks_by_what_it_runs_as() -> None:
    exec_, app = (
        SimpleNamespace(transport="exec"),
        SimpleNamespace(transport="app-server"),
    )
    assert held_mode("codex", "odd", "ask", exec_) == "ask"
    assert held_mode("codex", "odd", "ask", app) == "odd"  # it runs read-only


def test_every_mode_is_ranked() -> None:
    for engine, valid in VALID_PERMISSION_MODES_BY_ENGINE.items():
        order = PERMISSION_MODE_STRICTNESS[engine]
        assert len(order) == len(set(order))
        runner = _claude() if engine == "claude" else None
        for mode in (*valid, None):
            assert real_permission_mode(engine, mode, runner) in order


# --- the record ---------------------------------------------------------------


def test_the_record_is_bounded_and_goes_when_the_run_starts() -> None:
    for n in range(arrival_mode._RECORDS_MAX + 50):
        arrival_mode.note_arrival(CHAT, n, {"claude": (None, "plan")})
    assert len(arrival_mode._RECORDS) == arrival_mode._RECORDS_MAX
    assert not arrival_mode.waiting(CHAT, 0)
    last = arrival_mode._RECORDS_MAX + 49
    arrival_mode.set_note(CHAT, last, "note")
    assert arrival_mode.started(CHAT, last) == "note"
    assert arrival_mode.started(CHAT, last) is None
    assert arrival_mode.arrival_modes(CHAT, last, "claude") == []


def test_messages_that_run_as_one_are_held_to_each_ones_mode() -> None:
    """Merged messages and albums, whichever of them the run is started for."""
    for message_id, mode in ((1, "plan"), (2, None), (3, "safe")):
        arrival_mode.note_arrival(CHAT, message_id, {"codex": (None, mode)})
    arrival_mode.join(CHAT, (1, 2, 99))
    assert arrival_mode.arrival_modes(CHAT, 1, "codex") == ["plan", None]
    assert arrival_mode.arrival_modes(CHAT, 2, "codex") == ["plan", None]
    assert arrival_mode.arrival_modes(CHAT, 3, "codex") == ["safe"]
    assert arrival_mode.started(CHAT, 2) is None
    assert not arrival_mode.waiting(CHAT, 1) and arrival_mode.waiting(CHAT, 3)


def test_only_commands_sent_before_the_message_change_its_mode() -> None:
    before, after = object(), object()
    chat = {"claude": (None, "plan")}
    arrival_mode.note_arrival(CHAT, 1, chat, awaiting=[before])
    arrival_mode.note_arrival(CHAT, 2, chat, thread_id=7, awaiting=[before])
    arrival_mode.note_arrival(CHAT, 3, chat)

    def write(source: object | None, thread: int | None, mode: str | None) -> list:
        arrival_mode.SOURCE.set(source)
        arrival_mode.mode_written(CHAT, thread, "claude", mode)
        return [arrival_mode.arrival_modes(CHAT, n, "claude")[0] for n in (1, 2, 3)]

    assert write(after, None, "auto") == ["plan"] * 3
    assert write(None, None, "auto") == ["plan"] * 3
    assert write(before, None, "acceptEdits") == ["acceptEdits", "acceptEdits", "plan"]
    assert write(after, None, "auto") == ["acceptEdits", "acceptEdits", "plan"]
    # A topic's own setting wins over the chat's, and is only that topic's.
    assert write(before, 8, "default") == ["acceptEdits", "acceptEdits", "plan"]
    assert write(before, 7, "default") == ["acceptEdits", "default", "plan"]
    assert write(before, None, "auto") == ["auto", "default", "plan"]


async def test_the_mode_is_read_from_memory(tmp_path: Path) -> None:
    """The poll loop reads it for every message: never from a slow disk."""
    prefs = ChatPrefsStore(tmp_path / "prefs.json")
    topics = TopicStateStore(tmp_path / "topics.json")
    assert not prefs.loaded and not topics.loaded
    plan = EngineOverrides(permission_mode="plan")
    await prefs.set_engine_override(CHAT, "claude", plan)
    await topics.set_engine_override(CHAT, 7, "claude", plan)

    class NoDisk:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"disk: {name}")

    prefs._path = topics._path = NoDisk()  # type: ignore[assignment]
    assert prefs.loaded and topics.loaded
    assert prefs.peek_engine_override(CHAT, "claude") == plan
    assert prefs.peek_engine_override(CHAT, "codex") is None
    assert prefs.peek_engine_override(CHAT + 1, "claude") is None
    assert topics.peek_engine_override(CHAT, 7, "claude") == plan
    assert topics.peek_engine_override(CHAT, 8, "claude") is None


# --- what still wins ----------------------------------------------------------


@pytest.mark.parametrize(
    ("context", "held"),
    [
        (None, True),
        (RunContext(project="p"), True),
        # An approved plan's own run, a cron's.
        (RunContext(permission_mode="ask"), False),
        (RunContext(trigger_source="cron:x"), False),
    ],
)
def test_approved_plans_and_triggers_are_not_held(
    context: RunContext | None, held: bool
) -> None:
    arrival_mode.note_arrival(CHAT, 5, {"codex": (None, "plan")})
    runtime = TransportRuntime(
        router=_make_router(MockRunner(engine="codex")), projects=_empty_projects()
    )
    options = EngineRunOptions(model="m")
    out = telegram_loop._hold_to_arrival_mode(
        options,
        chat_id=CHAT,
        user_msg_id=5,
        engine="codex",
        context=context,
        runtime=runtime,
    )
    assert out == (replace(options, permission_mode="plan") if held else options)
    assert (arrival_mode.started(CHAT, 5) is not None) is held


# --- through the poll loop ----------------------------------------------------


class _Runner(MockRunner):
    """Records each run's mode; a prompt with "long" runs until ``release``."""

    def __init__(self, engine: str) -> None:
        super().__init__(engine=engine)
        self.runs: list[tuple[str, str | None]] = []
        self.release = anyio.Event()
        self.allowed_tools = DEFAULT_ALLOWED_TOOLS  # as Claude's own runner

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        options = get_run_options()
        self.runs.append((prompt, options.permission_mode if options else None))
        token = ResumeToken(engine=self.engine, value="conv-1")
        yield StartedEvent(engine=self.engine, resume=token, title="t")
        if "long" in prompt:
            await self.release.wait()
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")

    def mode_of(self, text: str) -> str | None:
        (mode,) = [mode for prompt, mode in self.runs if prompt.endswith(text)]
        return mode


def _msg(text: str, message_id: int, **changes: Any) -> TelegramIncomingMessage:
    message = TelegramIncomingMessage(
        transport="telegram",
        chat_id=CHAT,
        message_id=message_id,
        text=text,
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=1,
        chat_type="supergroup",
    )
    return replace(message, **changes)


class _Chat:
    def __init__(self, tmp_path: Path, engine: str, **cfg: Any) -> None:
        self.runner = _Runner(engine)
        self.transport = FakeTransport()
        self.engine = engine
        self.path = tmp_path / "untether.toml"
        self.prefs = shared_prefs_store(self.path)
        self.cfg = TelegramBridgeConfig(
            bot=FakeBot(),
            runtime=TransportRuntime(
                router=_make_router(self.runner),
                projects=_empty_projects(),
                config_path=self.path,
            ),
            chat_id=CHAT,
            startup_msg="",
            session_mode="chat",
            allowed_user_ids=(1, 2),
            exec_cfg=ExecBridgeConfig(
                transport=self.transport,
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            forward_coalesce_s=cfg.pop("forward_coalesce_s", 0.0),
            media_group_debounce_s=0.0,
            **cfg,
        )

    async def set_mode(self, mode: str | None) -> None:
        override = EngineOverrides(permission_mode=mode) if mode else None
        await self.prefs.set_engine_override(CHAT, self.engine, override)

    async def drive(self, *steps: Any, runs: int) -> None:
        """Messages, and async functions run in between; then all runs."""

        async def poller(_cfg: Any) -> AsyncIterator[Any]:
            for step in steps:
                if callable(step):
                    await anyio.sleep(0.05)
                    await step()
                    await anyio.sleep(0.05)
                else:
                    yield step
            self.runner.release.set()
            with anyio.fail_after(8):
                while len(self.runner.runs) < runs:
                    await anyio.sleep(0.01)
            await anyio.sleep(0.05)

        with anyio.fail_after(15):
            await telegram_loop.run_main_loop(self.cfg, poller)

    def shown(self) -> list[str]:
        calls = (*self.transport.send_calls, *self.transport.edit_calls)
        return [call["message"].text for call in calls]


@pytest.fixture
def chat(tmp_path: Path) -> Callable[..., _Chat]:
    return lambda engine="claude", **cfg: _Chat(tmp_path, engine, **cfg)


async def test_planmode_off_does_not_reach_a_waiting_message(
    chat: Callable[..., _Chat],
) -> None:
    """The report: planned when sent, then run without a plan."""
    c = chat()
    await c.set_mode("plan")
    await c.drive(
        _msg("long one", 10),
        lambda: anyio.sleep(0.1),
        _msg("/queue create z.txt", 11),
        lambda: anyio.sleep(0.1),
        _msg("/planmode off", 12),
        lambda: anyio.sleep(0.1),
        _msg("after that", 13),
        runs=3,
    )
    assert c.runner.mode_of("create z.txt") == "plan"
    assert c.runner.mode_of("after that") == "acceptEdits"
    held = [t for t in c.shown() if "Runs in plan mode, the mode it was sent in" in t]
    assert held
    assert not any("after that" in t for t in held)
    assert not arrival_mode.waiting(CHAT, 11) and not arrival_mode.waiting(CHAT, 13)


@pytest.mark.parametrize(
    ("engine", "sent_in", "then", "runs_in"),
    [
        ("codex", "plan", [None], "plan"),
        ("codex", "ask", ["review", None], "ask"),
        ("codex", None, ["safe"], "safe"),
        ("codex", "plan", [None, "safe"], "safe"),  # off, then stricter again
        ("claude", "plan", ["acceptEdits", "plan"], "plan"),
        ("claude", "default", ["bypassPermissions", "plan"], "plan"),
        ("claude", "default", ["plan", "bypassPermissions"], "default"),
        ("claude", None, ["default"], "default"),
        ("claude", None, ["acceptEdits"], "acceptEdits"),
        ("claude", "bypassPermissions", ["dontAsk"], "dontAsk"),
        ("claude", "dontAsk", ["bypassPermissions"], "dontAsk"),
        ("antigravity", "plan", [None], "plan"),
        ("antigravity", "ask", ["full"], "ask"),
        ("antigravity", None, ["ask"], "ask"),
    ],
)
async def test_the_last_setting_counts_only_if_it_is_stricter(
    chat: Callable[..., _Chat],
    engine: str,
    sent_in: str | None,
    then: list[str | None],
    runs_in: str | None,
) -> None:
    c = chat(engine)
    await c.set_mode(sent_in)

    async def change() -> None:
        for mode in then:
            await c.set_mode(mode)

    await c.drive(
        _msg("long one", 10), change_nothing, _msg("next", 11), change, runs=2
    )
    assert c.runner.mode_of("next") == runs_in
    held = any("the mode it was sent in" in text for text in c.shown())
    assert held is (runs_in != then[-1])


async def change_nothing() -> None:
    pass


async def test_two_people_in_a_group(chat: Callable[..., _Chat]) -> None:
    """One person's switch never loosens the other's waiting message."""
    c = chat()
    await c.set_mode("plan")
    await c.drive(
        _msg("long one", 10, sender_id=1),
        change_nothing,
        _msg("from one", 11, sender_id=1),
        lambda: c.set_mode("acceptEdits"),
        _msg("from two", 12, sender_id=2),
        runs=3,
    )
    assert c.runner.mode_of("from one") == "plan"
    assert c.runner.mode_of("from two") == "acceptEdits"


async def test_a_switch_sent_before_the_message_applies_to_it(
    chat: Callable[..., _Chat], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/planmode off` was sent first but lands later (#1265)."""
    c = chat()
    await c.set_mode("plan")
    _slow_settings(monkeypatch, 0.3)
    await c.drive(_msg("/planmode off", 10), _msg("hello", 11), runs=1)
    assert c.runner.mode_of("hello") == "acceptEdits"
    assert not any("the mode it was sent in" in text for text in c.shown())


def _slow_settings(monkeypatch: pytest.MonkeyPatch, delay_s: float) -> None:
    original = ChatPrefsStore.set_engine_override

    async def slow_set(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await anyio.sleep(delay_s)
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", slow_set)


@pytest.mark.parametrize(
    ("mode", "messages", "runs_in"),
    [
        # Both parts were sent after "off", which is still on its way.
        ("plan", ["/planmode off", "part one", "part two"], "acceptEdits"),
        # Only the second was: the first keeps the prompt in plan mode.
        ("plan", ["part one", "/planmode off", "part two"], "plan"),
        # "on" reaches the second part only, and is the strictest.
        ("acceptEdits", ["part one", "/planmode on", "part two"], "plan"),
        # Sent after both, so it can't loosen them.
        ("plan", ["part one", "part two", "/planmode off"], "plan"),
    ],
)
async def test_merged_parts_while_another_persons_switch_is_pending(
    chat: Callable[..., _Chat],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    messages: list[str],
    runs_in: str,
) -> None:
    c = chat(forward_coalesce_s=0.6)
    await c.set_mode(mode)
    _slow_settings(monkeypatch, 0.3)
    steps = [
        _msg(text, 10 + n, sender_id=2 if text.startswith("/") else 1)
        for n, text in enumerate(messages)
    ]
    await c.drive(*steps, runs=1)
    ((prompt, ran_in),) = c.runner.runs
    assert "part one" in prompt and "part two" in prompt
    assert ran_in == runs_in


async def test_settings_not_read_yet_are_read_first(
    chat: Callable[..., _Chat], tmp_path: Path
) -> None:
    """The first message after a restart."""
    await ChatPrefsStore(
        shared_prefs_store(tmp_path / "untether.toml")._path
    ).set_engine_override(CHAT, "claude", EngineOverrides(permission_mode="plan"))
    c = chat()
    c.prefs._loaded = False
    await c.drive(
        _msg("long one", 10),
        _msg("next", 11),
        lambda: c.set_mode("acceptEdits"),
        runs=2,
    )
    assert c.runner.mode_of("next") == "plan"


async def test_a_merged_prompt_takes_the_strictest(chat: Callable[..., _Chat]) -> None:
    c = chat(forward_coalesce_s=0.4)
    await c.set_mode("plan")
    await c.drive(
        _msg("part one", 10),
        lambda: c.set_mode("acceptEdits"),
        _msg("part two", 11),
        runs=1,
    )
    ((prompt, mode),) = c.runner.runs
    assert "part one" in prompt and "part two" in prompt
    assert mode == "plan"


async def test_a_topic_has_its_own_mode(chat: Callable[..., _Chat]) -> None:
    c = chat(topics=TelegramTopicsSettings(enabled=True, scope="main"))
    project = ProjectConfig(alias="p", path=c.path.parent, worktrees_dir=Path(".wt"))
    c.cfg.runtime = TransportRuntime(
        router=_make_router(c.runner),
        projects=ProjectsConfig(projects={"p": project}, default_project=None),
        config_path=c.path,
    )
    store = TopicStateStore(resolve_state_path(c.path))
    await store.set_context(CHAT, 7, RunContext(project="p"))
    await store.set_engine_override(
        CHAT, 7, "claude", EngineOverrides(permission_mode="plan")
    )
    topic = {"thread_id": 7, "is_topic_message": True, "is_forum": True}

    async def off() -> None:
        await store.set_engine_override(
            CHAT, 7, "claude", EngineOverrides(permission_mode="acceptEdits")
        )

    await c.drive(
        _msg("long one", 10, **topic),
        change_nothing,
        _msg("in the topic", 11, **topic),
        off,
        runs=2,
    )
    assert c.runner.mode_of("in the topic") == "plan"


@pytest.mark.parametrize("path", ["live follow-up", "steer"])
async def test_the_live_paths_resolve_the_same_mode(
    chat: Callable[..., _Chat], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A Plan first session takes the message; a looser one never does."""
    c = chat(followup_mode="steer" if path == "steer" else "queue")
    await c.set_mode("plan")
    seen: list[Any] = []

    async def inject(job: Any, *, options_for: Any, **_: Any) -> bool:
        await c.set_mode("acceptEdits")
        seen.append(await options_for(job))
        return False

    async def steer(_cfg: Any, *, run_options: Any, **_: Any) -> bool:
        await c.set_mode("acceptEdits")
        seen.append(await run_options(ResumeToken(engine="claude", value="conv-1")))
        return False

    if path == "steer":
        monkeypatch.setattr(telegram_loop, "maybe_steer", steer)
    else:
        monkeypatch.setattr("untether.live_followup.inject_live_followup", inject)
    text = "alone" if path == "steer" else "next"
    steps = [_msg("alone", 10)]
    if path != "steer":
        steps = [_msg("long one", 10), change_nothing, _msg("next", 11), change_nothing]
    await c.drive(*steps, runs=1 if path == "steer" else 2)
    assert seen and set(seen) == {EngineRunOptions(permission_mode="plan")}
    assert c.runner.mode_of(text) == "plan"


def test_an_edited_message_is_not_an_update_untether_asks_for() -> None:
    """So neither its text nor its mode changes while it waits; a deletion
    isn't reported to a bot at all."""
    import inspect

    from untether.telegram import parsing

    source = inspect.getsource(parsing.poll_incoming)
    assert 'allowed_updates=["message", "callback_query"]' in source
