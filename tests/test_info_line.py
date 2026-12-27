"""#243: ``[footer] show_info_line`` and its `/config` override hide the 🏷 line
on every card, and nothing else."""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests.telegram_fakes import FakeTransport, _make_router, make_cfg
from untether import live_sessions
from untether import runner_bridge as rb
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.directives import DirectiveError, parse_context_line
from untether.model import (
    Action,
    ActionEvent,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from untether.runner_bridge import ExecBridgeConfig, IncomingMessage, handle_message
from untether.runners.mock import (
    Emit,
    ErrorReturn,
    Raise,
    Return,
    ScriptRunner,
    ScriptStep,
    Wait,
)
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.scheduler import ThreadJob
from untether.session_costs import SessionCostLedger, set_session_cost_ledger
from untether.settings import FooterSettings, TelegramTopicsSettings
from untether.telegram.bridge import TelegramPresenter
from untether.telegram.chat_prefs import shared_prefs_store
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.telegram.commands.cancel import _edit_cancelled_message
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.loop import _send_queued_progress, run_main_loop
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramIncomingMessage
from untether.transport import MessageRef, RenderedMessage
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import (
    get_run_base_dir,
    reset_run_context,
    set_run_context,
)

pytestmark = pytest.mark.anyio

LABEL = "\N{LABEL}"
RESUME = "↩️"
HANG_S = 60  # only ends a hung test
WARN = "⚠️ Asked for auto mode — Claude Code is running default"
CONTEXT = "dir: proj @feat/x"
ENGINES = ("claude", "codex", "opencode", "pi", "antigravity")


@pytest.fixture(autouse=True)
def _ledger():
    set_session_cost_ledger(SessionCostLedger(path=None))
    # The dev log renderer needs seconds per traceback.
    with capture_logs():
        yield
    set_session_cost_ledger(None)


def _footer(monkeypatch: pytest.MonkeyPatch, **kw: bool) -> None:
    monkeypatch.setattr(rb, "_load_footer_settings", lambda: FooterSettings(**kw))


def _script(engine: str, *end: ScriptStep, **meta: str) -> ScriptRunner:
    warning = ActionEvent(
        engine=engine,
        action=Action(id="w1", kind="note", title=WARN),
        phase="completed",
        ok=True,
        level="warning",
    )
    return ScriptRunner(
        [
            Emit(
                StartedEvent(
                    engine=engine,
                    resume=ResumeToken(engine=engine, value="sess-243"),
                    meta={"model": "some-model", "permissionMode": "default", **meta},
                )
            ),
            Emit(warning),
            *end,
        ],
        engine=engine,
        resume_value="sess-243",
    )


async def _run(
    runner: ScriptRunner,
    *,
    options: EngineRunOptions | None = None,
    cancel: bool = False,
) -> list[RenderedMessage]:
    """Every message the run sent or edited, split chunks included."""
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=TelegramPresenter(), final_notify=True
    )
    running: dict[MessageRef, Any] = {}

    async def _cancel_once_warned() -> None:
        while not any(WARN in c["message"].text for c in transport.edit_calls):
            await anyio.sleep(0.01)
        next(iter(running.values())).cancel_requested.set()

    with apply_run_options(options), anyio.fail_after(HANG_S):
        async with anyio.create_task_group() as tg:
            if cancel:
                tg.start_soon(_cancel_once_warned)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                context_line=CONTEXT,
                running_tasks=running,
            )
    out = []
    for call in [*transport.send_calls, *transport.edit_calls]:
        out += [call["message"], *(call["message"].extra.get("followups") or [])]
    return out


def _last(messages: list[RenderedMessage], marker: str) -> str:
    return [m.text for m in messages if marker in m.text][-1]


@pytest.mark.parametrize(
    ("setting", "override", "shown"),
    [
        (True, None, True),
        (False, None, False),
        (True, False, False),
        (False, True, True),
    ],
)
async def test_setting_and_override_decide(
    monkeypatch: pytest.MonkeyPatch,
    setting: bool,
    override: bool | None,
    shown: bool,
) -> None:
    _footer(monkeypatch, show_info_line=setting, show_api_cost=False)
    messages = await _run(
        _script("claude", Return(answer="ANSWER")),
        options=EngineRunOptions(show_info_line=override),
    )
    final = _last(messages, "ANSWER")
    assert (f"{LABEL} {CONTEXT} | some-model · default" in final) is shown
    assert any(LABEL in m.text for m in messages) is shown
    assert RESUME in final


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("end", ["final", "error", "raise", "cancel"])
async def test_hidden_on_every_card_of_every_engine(
    monkeypatch: pytest.MonkeyPatch, engine: str, end: str
) -> None:
    _footer(monkeypatch, show_info_line=False)
    step: ScriptStep = {
        "final": Return(answer="ANSWER"),
        "error": ErrorReturn(error="boom"),
        "raise": Raise(RuntimeError("boom")),
        "cancel": Wait(anyio.Event()),
    }[end]
    messages = await _run(_script(engine, step), cancel=end == "cancel")
    marker = {"final": "ANSWER", "cancel": "cancelled"}.get(end, "boom")
    card = _last(messages, marker)
    assert f"{engine} resume sess-243" in card
    assert not any(LABEL in m.text or CONTEXT in m.text for m in messages)


async def test_warning_rows_and_footers_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The permission-mode mismatch is an action row and 🔒 a footer line of
    its own: neither is part of the 🏷 line."""
    _footer(monkeypatch, show_info_line=False, show_api_cost=True)
    unattended = {"trigger": "cron:x", "denied": {"Write": 1}}
    messages = await _run(
        _script(
            "claude",
            Return(
                answer="ANSWER",
                usage={"total_cost_usd": 1.03, "unattended": unattended},
            ),
        )
    )
    final = _last(messages, "ANSWER")
    assert "🔒 unattended (cron:x) · denied Write" in final
    # The first footer line is set apart from the answer, the rest follow it.
    assert "ANSWER\n\n💰$1.03" in final
    assert final.index("💰") < final.index("🔒") < final.index(RESUME)

    cancelled = await _run(_script("claude", Wait(anyio.Event())), cancel=True)
    assert WARN in _last(cancelled, "cancelled")


@pytest.mark.parametrize("shown", [True, False])
@pytest.mark.parametrize("end", ["final", "error", "cancel"])
async def test_a_warning_in_the_mode_label_survives_hiding(
    monkeypatch: pytest.MonkeyPatch, shown: bool, end: str
) -> None:
    """agy's label is the only place each run says that agy may write outside
    the project (its ⚠️ row shows once), so it gets its own line."""
    _footer(monkeypatch, show_info_line=shown)
    label = "workspace (agy allows files outside the project)"
    step: ScriptStep = {
        "final": Return(answer="ANSWER"),
        "error": ErrorReturn(error="boom"),
        "cancel": Wait(anyio.Event()),
    }[end]
    runner = _script("antigravity", step, permissionMode=label, modeWarning=label)
    messages = await _run(runner, cancel=end == "cancel")
    marker = {"final": "ANSWER", "error": "boom", "cancel": "cancelled"}[end]
    card = _last(messages, marker)
    assert card.count(label) == 1
    assert (f"⚠️ {label}" in card.splitlines()) is not shown
    assert (LABEL in card) is shown


def test_a_resume_marker_in_the_answer_is_not_split() -> None:
    answer = "It prints:\n\n↩️ `x`\nand more"
    msg = RenderedMessage(text=f"{answer}\n\n↩️ `codex resume s`", extra={})
    out = rb._insert_footer_line(msg, "\n💰 $1")
    assert out.text == f"{answer}\n💰 $1\n\n↩️ `codex resume s`"
    # No resume line of its own: the footer goes after the answer.
    out = rb._insert_footer_line(RenderedMessage(text=answer, extra={}), "\n💰 $1")
    assert out.text == f"{answer}\n💰 $1"


async def test_split_final_hidden_keeps_footer_and_resume_on_last_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _footer(monkeypatch, show_info_line=False, show_api_cost=True)
    answer = "\n\n".join(f"Paragraph {i}. " + "word " * 120 for i in range(12))
    messages = await _run(
        _script("claude", Return(answer=answer, usage={"total_cost_usd": 1.03}))
    )
    chunks = [m.text for m in messages if "Paragraph" in m.text]
    assert len(chunks) > 1
    assert not any(LABEL in c for c in chunks)
    assert "\n\n💰$1.03" in chunks[-1] and RESUME in chunks[-1]


async def test_footer_after_a_code_block_stays_out_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no 🏷 line in between, the block's entity used to grow over the
    cost line."""
    _footer(monkeypatch, show_info_line=False, show_api_cost=True)
    messages = await _run(
        _script(
            "claude",
            Return(answer="Run:\n\n```sh\nls\n```", usage={"total_cost_usd": 1.03}),
        )
    )
    final = next(m for m in reversed(messages) if "Run:" in m.text)
    pre = next(e for e in final.extra["entities"] if e["type"] == "pre")
    raw = final.text.encode("utf-16-le")
    covered = raw[pre["offset"] * 2 : (pre["offset"] + pre["length"]) * 2]
    assert covered.decode("utf-16-le").strip() == "ls"


@pytest.mark.parametrize("shown", [True, False])
async def test_reply_recovers_the_project_only_from_a_shown_line(
    monkeypatch: pytest.MonkeyPatch, shown: bool
) -> None:
    """The documented trade-off: hidden, a reply runs in the chat's (or
    topic's) own project; the session still comes from the resume line."""
    _footer(monkeypatch, show_info_line=shown)
    runner = _script("claude", Return(answer="ANSWER"))
    replied_to = _last(await _run(runner), "ANSWER")
    projects = {
        key: ProjectConfig(
            alias=key, path=Path("."), worktrees_dir=Path(".wt"), chat_id=chat
        )
        for key, chat in (("proj", None), ("chatproj", -42), ("topicproj", None))
    }
    runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(
            projects=projects, default_project=None, chat_map={-42: "chatproj"}
        ),
    )
    from_line = RunContext(project="proj", branch="feat/x")

    in_chat = runtime.resolve_message(
        text="and now?", reply_text=replied_to, chat_id=-42
    )
    assert in_chat.context == (from_line if shown else RunContext(project="chatproj"))
    assert in_chat.resume_token == ResumeToken(engine="claude", value="sess-243")

    topic = RunContext(project="topicproj", branch="main")
    in_topic = runtime.resolve_message(
        text="and now?", reply_text=replied_to, ambient_context=topic, chat_id=-42
    )
    assert in_topic.context == (from_line if shown else topic)


@pytest.mark.parametrize(
    ("setting", "override", "shown"),
    [(True, None, True), (False, None, False), (True, False, False)],
)
async def test_queued_and_dropped_cards_follow_the_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    setting: bool,
    override: bool | None,
    shown: bool,
) -> None:
    _footer(monkeypatch, show_info_line=setting)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    config_path = tmp_path / "untether.toml"
    cfg.runtime = TransportRuntime(
        router=_make_router(ScriptRunner([], engine="codex")),
        projects=ProjectsConfig(
            projects={
                "proj": ProjectConfig(
                    alias="proj", path=Path("."), worktrees_dir=Path(".wt")
                )
            },
            default_project=None,
        ),
        config_path=config_path,
    )
    await shared_prefs_store(config_path).set_engine_override(
        123, "codex", EngineOverrides(show_info_line=override)
    )
    token = ResumeToken(engine="codex", value="sid")
    context = RunContext(project="proj")
    ref = await _send_queued_progress(
        cfg,
        chat_id=123,
        user_msg_id=9,
        thread_id=None,
        resume_token=token,
        context=context,
    )
    assert ref is not None
    await _edit_cancelled_message(cfg, ref, ThreadJob(123, 9, "hi", token, context))
    for call in (transport.send_calls[-1], transport.edit_calls[-1]):
        assert ("dir: proj" in call["message"].text) is shown


# --- a hidden line can't be faked by the answer --------------------------------


class _CwdRunner(ScriptRunner):
    """Records the folder each run got."""

    def __init__(self) -> None:
        super().__init__(
            [Return(answer="ok")], engine="codex", resume_value="session-1"
        )
        self.folders: list[Path | None] = []

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        self.folders.append(get_run_base_dir())
        async for event in super().run(prompt, resume):
            yield event


async def _reply_to_answer(
    tmp_path: Path,
    answer: str,
    *,
    text: str = "and now?",
    chat: EngineOverrides | None = None,
    topic: EngineOverrides | None = None,
    first: str | None = None,
    forget: bool = False,
) -> tuple[_CwdRunner, FakeTransport]:
    """Send one reply to a bot message that reads *answer* through the poll
    loop, in a chat bound to ``mine`` (in a topic bound to it, with *topic*).
    *first* is run before it as ``session-1``; *forget*: Untether restarted
    in between."""
    projects = {}
    for key in ("mine", "other"):
        (tmp_path / key).mkdir()
        projects[key] = ProjectConfig(
            alias=key,
            path=tmp_path / key,
            worktrees_dir=Path(".wt"),
            chat_id=123 if key == "mine" else None,
        )
    config_path = tmp_path / "untether.toml"
    saved = ResumeToken(engine="codex", value="mine-session")
    await ChatSessionStore(resolve_sessions_path(config_path)).set_session_resume(
        123, 123, saved
    )
    runner = _CwdRunner()
    transport = FakeTransport()
    cfg = replace(make_cfg(transport, runner), session_mode="chat")
    cfg.runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(
            projects=projects, default_project=None, chat_map={123: "mine"}
        ),
        config_path=config_path,
    )
    await shared_prefs_store(config_path).set_engine_override(123, "codex", chat)
    if topic is not None:
        cfg = replace(cfg, topics=TelegramTopicsSettings(enabled=True, scope="main"))
        store = TopicStateStore(resolve_state_path(config_path))
        await store.set_context(123, 77, RunContext(project="mine"))
        await store.set_engine_override(123, 77, "codex", topic)

    async def poller(_cfg: Any):
        if first is not None:
            yield TelegramIncomingMessage(
                transport="telegram",
                chat_id=123,
                message_id=10,
                text=first,
                reply_to_message_id=None,
                reply_to_text=None,
                sender_id=123,
                chat_type="supergroup",
            )
            while ("codex", "session-1") not in live_sessions._SESSION_OWNER:
                await anyio.sleep(0.01)
            if forget:
                live_sessions._SESSION_OWNER.clear()
        yield TelegramIncomingMessage(
            transport="telegram",
            chat_id=123,
            message_id=30,
            text=text,
            reply_to_message_id=20,
            reply_to_text=answer,
            reply_to_is_bot=True,
            reply_to_sender_id=1,  # FakeBot.get_me().id
            sender_id=123,
            chat_type="supergroup",
            thread_id=77 if topic is not None else None,
            is_topic_message=True if topic is not None else None,
            is_forum=topic is not None,
        )

    with anyio.fail_after(HANG_S):
        await run_main_loop(cfg, poller)
    return runner, transport


RESUME_LINE = "↩️ `codex resume session-1`"
HIDDEN = EngineOverrides(show_info_line=False)
SHOWN = EngineOverrides(show_info_line=True)


@pytest.mark.parametrize(
    "written", ["dir: other @main", "`ctx: nosuch`", "🏷 dir: other"]
)
@pytest.mark.parametrize("text", ["and now?", "/continue and now?"])
async def test_hidden_a_model_written_dir_line_never_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, written: str, text: str
) -> None:
    """With no 🏷 line of ours, a ``dir:`` line can only be the answer's own
    text: the reply runs in the chat's project, with no "unknown project"."""
    _footer(monkeypatch, show_info_line=False)
    runner, transport = await _reply_to_answer(
        tmp_path, f"Add this to the file:\n{written}\n\n{RESUME_LINE}", text=text
    )
    assert runner.folders == [tmp_path / "mine"]
    if text == "and now?":
        prompt, resume = runner.calls[0]
        assert resume == ResumeToken(engine="codex", value="session-1")
        assert written in prompt  # still there as reply context (#736)
    assert not any("unknown project" in c["message"].text for c in transport.send_calls)


async def test_shown_routing_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _footer(monkeypatch, show_info_line=True)
    known = tmp_path / "known"
    known.mkdir()
    runner, _ = await _reply_to_answer(
        known, f"ANSWER\n\n🏷 dir: other | gpt\n{RESUME_LINE}"
    )
    assert runner.folders == [known / "other"]
    assert runner.calls[0][1] == ResumeToken(engine="codex", value="session-1")

    unknown = tmp_path / "unknown"
    unknown.mkdir()
    runner, transport = await _reply_to_answer(unknown, "ANSWER\n\n🏷 dir: nosuch")
    assert runner.calls == []
    assert any("unknown project" in c["message"].text for c in transport.send_calls)


@pytest.mark.parametrize(
    ("answer", "folder"),
    [
        ("ANSWER", "other"),
        ("name: demo\ndir: dist", "other"),  # the answer's own line
        ("🏷 dir: mine | gpt\n\nThat was the card.", "other"),  # a quoted card
        ("Set this:\nctx: mine\n\nThen restart.", "other"),  # an old one, quoted
        ("Set this:\nctx: mine\n✅ Then restart.", "other"),
        ("Set this:\nctx: mine\n⚠️ Costs 5 dollars", "other"),
        ("Set this:\nctx: mine\n🔢 2 more steps", "other"),
        ("Set this:\nctx: mine\n💰 $5.00 is what it costs", "other"),
        (
            "ANSWER\n\n`ctx: mine`\n💰 $0.10 · 3 turns · 1m 5s API · 1.2k in / 300 out\n⚡ 5h: 45% (2h 15m) | 7d: 30% (4d 3h)",
            "mine",
        ),
        ("ANSWER\n\n`ctx: mine`\n💰 $0.10 · 3 turns", "mine"),  # an old footer
        ("ANSWER\n\n🏷 dir: mine | gpt", "mine"),  # sent with the line shown
        ("ANSWER\n\n🏷 gpt · workspace\n💰 $0.10", "mine"),  # with no project
    ],
)
@pytest.mark.parametrize("override", [None, SHOWN])
async def test_1870_a_line_shown_again_does_not_lose_the_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: str,
    folder: str,
    override: EngineOverrides | None,
) -> None:
    """The answer from ``other`` was sent while the 🏷 line was hidden."""
    _footer(monkeypatch, show_info_line=override is None)
    runner, _ = await _reply_to_answer(
        tmp_path, f"{answer}\n\n{RESUME_LINE}", first="/other hi", chat=override
    )
    assert runner.folders == [tmp_path / "other", tmp_path / folder]
    assert runner.calls[1][1] == ResumeToken(engine="codex", value="session-1")


@pytest.mark.parametrize("shown", [True, False])
async def test_1828_reply_to_a_part_that_quotes_a_whole_footer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shown: bool
) -> None:
    """The quoted project was ignored but the quoted session wasn't: the reply
    resumed another project's session in the chat's own folder."""
    _footer(monkeypatch, show_info_line=shown)
    runner, _ = await _reply_to_answer(
        tmp_path, f"🏷 dir: other | gpt\n\n{RESUME_LINE}\n\nThe rest of part one."
    )
    assert runner.folders == [tmp_path / "mine"]
    assert runner.calls[0][1] == ResumeToken(engine="codex", value="mine-session")


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        (f"done\n\n`ctx: removed`\n\n{RESUME_LINE}", True),  # our old footer
        (f"done\n\nctx: removed\n💰 $0.10 · 3 turns\n\n{RESUME_LINE}", True),
        ("ctx: removed\n💰 $0.10 · 3 turns", False),
        (f"ctx: removed\n\nthe answer\n\n{RESUME_LINE}", False),
        (f"dir: removed\n\n{RESUME_LINE}", False),
    ],
)
def test_1828_an_old_footer_of_a_removed_project_is_refused(
    text: str, refused: bool
) -> None:
    projects = ProjectsConfig(projects={})
    if refused:
        with pytest.raises(DirectiveError, match="unknown project 'removed'"):
            parse_context_line(text, projects=projects)
    else:
        assert parse_context_line(text, projects=projects) is None


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("shown", [True, False])
@pytest.mark.parametrize("end", ["final", "error", "cancel"])
async def test_1828_reply_finds_the_session_in_every_engines_footer(
    monkeypatch: pytest.MonkeyPatch, engine: str, shown: bool, end: str
) -> None:
    """Each engine's own resume line on its cards, below an answer that quotes
    another engine's footer."""
    from untether.router import AutoRouter, RunnerEntry
    from untether.runners.antigravity import AntigravityRunner
    from untether.runners.claude import ClaudeRunner
    from untether.runners.codex import CodexRunner
    from untether.runners.opencode import OpenCodeRunner
    from untether.runners.pi import PiRunner

    real: dict[str, Any] = {
        "claude": ClaudeRunner(claude_cmd="claude"),
        "codex": CodexRunner(codex_cmd="codex", extra_args=[]),
        "opencode": OpenCodeRunner(opencode_cmd="opencode"),
        "pi": PiRunner(extra_args=[], model=None, provider=None),
        "antigravity": AntigravityRunner(),
    }
    router = AutoRouter(
        entries=[RunnerEntry(engine=key, runner=r) for key, r in real.items()],
        default_engine="claude",
    )
    own = ResumeToken(
        engine=engine,
        value="ses_4f2a9c1b7"
        if engine == "opencode"
        else "8b2d2b30-abcd-4234-9678-deadbeef0000",
    )
    other = "codex" if engine == "claude" else "claude"
    quoted = real[other].format_resume(
        ResumeToken(engine=other, value="11111111-abcd-4234-9678-deadbeef0000")
    )
    answer = f"🏷 dir: other | gpt\n\n↩️ {quoted}\n\nThat was the card."
    step: ScriptStep = {
        "final": Return(answer=answer, usage={"total_cost_usd": 0.5}),
        "error": ErrorReturn(error="boom", answer=answer),
        "cancel": Wait(anyio.Event()),
    }[end]
    runner = _script(engine, step)
    monkeypatch.setattr(
        runner, "format_resume", lambda _t: real[engine].format_resume(own)
    )
    _footer(monkeypatch, show_info_line=shown)
    messages = await _run(runner, cancel=end == "cancel")
    marker = "cancelled" if end == "cancel" else "That was the card."
    card = _last(messages, marker)
    assert router.resolve_resume("and now?", card) == own
    # #1849: its resume line pasted as the chat shows it, arrow and all.
    (line,) = [ln for ln in card.splitlines() if ln.startswith("↩️") and own.value in ln]
    assert router.resolve_resume(f"{line}\ncarry on", None) == own
    assert router.resolve_resume(f"carry on\n  {line}", None) == own


YAML = "name: demo\ndir: dist\ntarget: es2022"


@pytest.mark.parametrize(
    ("footer", "folder"),
    [
        ("🏷 dir: other | gpt · workspace", "other"),
        ("🏷 gpt · workspace", "mine"),  # a chat with no project
        ("", "mine"),  # the first part of a split answer
    ],
)
async def test_1828_reply_to_an_answer_with_its_own_dir_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, footer: str, folder: str
) -> None:
    """YAML in the answer failed the reply with "unknown project 'dist'"
    before the real footer was read. A card quoted in the answer doesn't
    route either."""
    _footer(monkeypatch, show_info_line=True)
    runner, transport = await _reply_to_answer(
        tmp_path, f"{YAML}\n\n{footer}\n{RESUME_LINE}"
    )
    assert runner.folders == [tmp_path / folder]
    assert not any("unknown project" in c["message"].text for c in transport.send_calls)


@pytest.mark.parametrize(
    ("text", "project", "branch"),
    [
        (f"{YAML}\n🏷 dir: other @feat/x | gpt", "other", "feat/x"),
        ("dir: mine\n🏷 dir: other", "other", None),
        ("🏷 dir: gone | gpt\n\ndone\n\n🏷 dir: other", "other", None),
        ("🏷 dir: other | gpt\n\ndone\n\n🏷 gpt · workspace", None, None),
        (YAML, None, None),
        ("dir: other", None, None),
        # The first part of a split answer: a whole footer quoted, then text.
        ("🏷 dir: other | gpt\n↩️ codex resume x\n\nand so on", None, None),
        ("🏷 dir: gone | gpt\nmore text", None, None),
        ("done\n\n🏷 dir: other | gpt\n💰 $0.10\n\n↩️ codex resume x", "other", None),
        # The footer from before the 🏷, still read (documented).
        ("done\n`ctx: other @main`", "other", "main"),
        ("ctx: dist\n", None, None),
        ("ctx: other\n🏷 dir: mine", "mine", None),
    ],
)
def test_1828_only_the_footer_names_the_project(
    text: str, project: str | None, branch: str | None
) -> None:
    projects = ProjectsConfig(
        projects={
            key: ProjectConfig(alias=key, path=Path("."), worktrees_dir=Path("."))
            for key in ("mine", "other")
        }
    )
    found = parse_context_line(text, projects=projects)
    assert (found and found.project, found and found.branch) == (project, branch)


def test_1828_every_footer_line_leads_with_an_emoji() -> None:
    """What ``parse_context_line`` allows below the 🏷 line."""
    from untether.markdown import starts_with_pictograph

    rb._UNATTENDED_HINTED.clear()
    rb._SAFEGUARD_HINTED.clear()
    footers = [
        rb._TIME_LIMIT_FOOTER,
        rb._UNTRUSTED_PROJECT_FOOTER,
        rb._unattended_footer({"trigger": "cron:x", "denied": {"Write": 2}}),
        rb._unattended_footer({"trigger": "webhook:y", "read_only": "plan"}),
        rb._safeguard_footer({"stops": 1, "category": "cyber"}, "s1"),
        rb._safeguard_footer({"stops": 2}, "s2"),
    ]
    for line in "\n".join(footers).splitlines():
        assert not line.strip() or starts_with_pictograph(line), line


@pytest.mark.parametrize(
    ("setting", "chat", "topic", "folder"),
    [
        (True, HIDDEN, None, "mine"),
        (False, SHOWN, None, "other"),
        (True, SHOWN, HIDDEN, "mine"),
        (False, HIDDEN, SHOWN, "other"),
        (False, None, EngineOverrides(), "mine"),
    ],
)
async def test_reply_routing_follows_topic_then_chat_then_setting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    setting: bool,
    chat: EngineOverrides | None,
    topic: EngineOverrides | None,
    folder: str,
) -> None:
    _footer(monkeypatch, show_info_line=setting)
    runner, _ = await _reply_to_answer(
        tmp_path, "ANSWER\n\n🏷 dir: other", chat=chat, topic=topic
    )
    assert runner.folders == [tmp_path / folder]


@pytest.mark.parametrize("answer", ["Fixed.", "Fixed.\ndir: nosuch"])
async def test_hidden_reply_goes_back_to_the_sessions_own_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str
) -> None:
    """`/other …` in a chat bound to ``mine``, then a reply to its answer: the
    session carries on in ``other``, and ``mine``'s saved one stays (#1269)."""
    _footer(monkeypatch, show_info_line=False)
    runner, _ = await _reply_to_answer(
        tmp_path, f"{answer}\n\n{RESUME_LINE}", first="/other fix x"
    )
    assert runner.folders == [tmp_path / "other"] * 2
    assert [resume for _, resume in runner.calls] == [
        None,
        ResumeToken(engine="codex", value="session-1"),
    ]
    store = ChatSessionStore(resolve_sessions_path(tmp_path / "untether.toml"))
    assert await store.get_session_resume(123, 123, "codex") == ResumeToken(
        engine="codex", value="mine-session"
    )


async def test_hidden_reply_after_a_restart_uses_the_chats_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record is in memory only (documented)."""
    _footer(monkeypatch, show_info_line=False)
    runner, _ = await _reply_to_answer(
        tmp_path, f"Fixed.\n\n{RESUME_LINE}", first="/other fix x", forget=True
    )
    assert runner.folders == [tmp_path / "other", tmp_path / "mine"]


@pytest.mark.parametrize("why", ["another_chat", "project_removed"])
async def test_hidden_reply_ignores_a_record_that_does_not_fit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, why: str
) -> None:
    _footer(monkeypatch, show_info_line=False)
    project = "gone" if why == "project_removed" else "other"
    token = set_run_context(RunContext(project=project))
    try:
        live_sessions.record_session_owner(
            "codex", "session-1", 999 if why == "another_chat" else 123
        )
    finally:
        reset_run_context(token)
    runner, _ = await _reply_to_answer(tmp_path, f"Fixed.\n\n{RESUME_LINE}")
    assert runner.folders == [tmp_path / "mine"]


def test_every_routing_caller_reads_the_filtered_reply_text() -> None:
    """``routing_reply_text`` is where authorship (#1583) and the hidden line
    are applied, so no caller may pass the raw replied-to text."""
    src = Path(rb.__file__).parent
    seen = 0
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "resolve_message"
            ):
                seen += 1
                arg = next(k.value for k in node.keywords if k.arg == "reply_text")
                assert (
                    (
                        isinstance(arg, ast.Attribute)
                        and arg.attr == "routing_reply_text"
                    )
                    or (
                        # the poll loop's own look-up, already without `dir:` lines
                        isinstance(arg, ast.Name) and arg.id == "reply_text"
                    )
                    or (
                        # `/at` reads no replied-to text
                        isinstance(arg, ast.Constant) and arg.value is None
                    )
                ), f"{path.name}:{node.lineno}"
    assert seen >= 11
