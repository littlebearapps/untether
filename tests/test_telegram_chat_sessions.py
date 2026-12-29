import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.telegram_fakes import FakeTransport, _make_router, make_cfg
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.model import CompletedEvent, ResumeToken
from untether.runners.mock import Return, ScriptRunner
from untether.settings import TelegramTopicsSettings
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.telegram.loop import run_main_loop
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramIncomingMessage
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import get_run_base_dir

ENGINES = ("claude", "codex", "antigravity", "opencode", "pi")
# #1864: agy goes on working in the folder a conversation started in.
BOUND = ("antigravity", "opencode", "pi")


@pytest.mark.anyio
async def test_chat_sessions_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "telegram_chat_sessions_state.json"
    store = ChatSessionStore(path)
    await store.set_session_resume(1, None, ResumeToken(engine="codex", value="abc123"))
    await store.set_session_resume(1, 42, ResumeToken(engine="claude", value="res-1"))

    stored_private = await store.get_session_resume(1, None, "codex")
    stored_group = await store.get_session_resume(1, 42, "claude")
    assert stored_private == ResumeToken(engine="codex", value="abc123")
    assert stored_group == ResumeToken(engine="claude", value="res-1")

    store2 = ChatSessionStore(path)
    stored_private_2 = await store2.get_session_resume(1, None, "codex")
    stored_group_2 = await store2.get_session_resume(1, 42, "claude")
    assert stored_private_2 == ResumeToken(engine="codex", value="abc123")
    assert stored_group_2 == ResumeToken(engine="claude", value="res-1")


@pytest.mark.anyio
async def test_chat_sessions_store_clear(tmp_path) -> None:
    path = tmp_path / "telegram_chat_sessions_state.json"
    store = ChatSessionStore(path)
    await store.set_session_resume(2, None, ResumeToken(engine="codex", value="one"))
    await store.set_session_resume(2, 77, ResumeToken(engine="codex", value="two"))

    await store.clear_sessions(2, None)
    assert await store.get_session_resume(2, None, "codex") is None
    assert await store.get_session_resume(2, 77, "codex") == ResumeToken(
        engine="codex",
        value="two",
    )


@pytest.mark.anyio
async def test_chat_sessions_store_drops_sessions_on_cwd_change(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "telegram_chat_sessions_state.json"
    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()

    monkeypatch.chdir(dir1)
    store = ChatSessionStore(path)
    await store.set_session_resume(1, None, ResumeToken(engine="codex", value="abc123"))
    assert await store.get_session_resume(1, None, "codex") == ResumeToken(
        engine="codex", value="abc123"
    )

    store2 = ChatSessionStore(path)
    assert await store2.sync_startup_cwd(Path.cwd()) is False
    assert await store2.get_session_resume(1, None, "codex") == ResumeToken(
        engine="codex", value="abc123"
    )

    monkeypatch.chdir(dir2)
    store3 = ChatSessionStore(path)
    assert await store3.sync_startup_cwd(Path.cwd()) is True
    assert await store3.get_session_resume(1, None, "codex") is None


# --- #1843: a session that can't leave its project ------------------------------

HERE, ELSEWHERE = RunContext(project="mine"), RunContext(project="other", branch="dev")


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("topic", [False, True])
@pytest.mark.parametrize(
    "THERE", [ELSEWHERE, RunContext(project="mine", branch="dev")], ids=["other", "dev"]
)
async def test_1843_saved_session_per_project_where_it_is_bound_to_one(
    tmp_path: Path, engine: str, topic: bool, THERE: RunContext
) -> None:
    path = tmp_path / "state.json"
    store = TopicStateStore(path) if topic else ChatSessionStore(path)
    bound = engine in BOUND
    first, second = (ResumeToken(engine=engine, value=v) for v in ("s1", "s2"))
    await store.set_session_resume(1, 7, first, context=HERE)
    found = await store.get_session_resume(1, 7, engine, context=THERE)
    assert found == (None if bound else first)
    place = await store.session_kept_elsewhere(1, 7, engine, THERE)
    assert place == (HERE if bound else None)

    await store.set_session_resume(1, 7, second, context=THERE)
    back = await store.get_session_resume(1, 7, engine, context=HERE)
    assert back == (first if bound else second)
    if isinstance(store, TopicStateStore):
        snapshot = await store.get_thread(1, 7)
        assert snapshot is not None and list(snapshot.sessions) == [engine]

    # A failed resume clears the one it names; /new clears them all.
    # One that failed in another project leaves the healthy session there alone.
    if bound:
        assert not await store.clear_engine_session(
            1, 7, engine, resume="s1", context=THERE
        )
    assert await store.clear_engine_session(1, 7, engine, resume="s2", context=THERE)
    assert await store.get_session_resume(1, 7, engine, context=THERE) is None
    assert not await store.clear_engine_session(1, 7, engine, resume="gone")
    kept = await store.get_session_resume(1, 7, engine, context=HERE)
    assert kept == (first if bound else None)
    await store.clear_sessions(1, 7)
    assert await store.session_kept_elsewhere(1, 7, engine, THERE) is None


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["opencode", "pi"])
async def test_1843_session_saved_before_the_update_is_still_found(
    tmp_path: Path, engine: str
) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        f'{{"version":1,"chats":{{"1:chat":{{"sessions":{{"{engine}":'
        '{"resume":"old"}}}}}'
    )
    store = ChatSessionStore(path)
    old = await store.get_session_resume(1, None, engine, context=HERE)
    assert old == ResumeToken(engine=engine, value="old")
    await store.set_session_resume(1, None, old, context=HERE)
    assert await store.get_session_resume(1, None, engine, context=ELSEWHERE) is None


UPDATED = "🆕 Antigravity started a new conversation because of the Untether update."


@pytest.mark.anyio
@pytest.mark.parametrize("topic", [False, True])
@pytest.mark.parametrize("ctx_first", [False, True])
async def test_1864_agy_starts_afresh_once_after_the_update(
    tmp_path: Path, topic: bool, ctx_first: bool
) -> None:
    """Nobody knows which project the old entry was for. It goes with the next
    save, so the note comes once; its resume line still works."""
    old = ResumeToken(engine="antigravity", value="old-conversation")
    config = tmp_path / "untether.toml"
    if topic:
        store: Any = TopicStateStore(resolve_state_path(config))
        await store.set_context(123, 77, HERE)
        path, chats = resolve_state_path(config), "threads"
    else:
        path, chats = resolve_sessions_path(config), "chats"
        store = ChatSessionStore(path)
    key = (123, 77) if topic else (123, None)
    # A newer version's entry too: back on rc10 and forward again.
    away = RunContext(project="other", branch="dev")
    await store.set_session_resume(
        *key, ResumeToken(engine="antigravity", value="s0"), context=away
    )
    state = json.loads(path.read_text())
    (entry,) = state[chats].values()
    entry["sessions"]["antigravity"] = {"resume": old.value}
    path.write_text(json.dumps(state))

    runner = _SessionPerRun([Return(answer="ok")], engine="antigravity")
    texts = [
        *(["/ctx set other"] if ctx_first else []),
        *("/ctx set mine", "one", "two"),
        f"{runner.format_resume(old)}\nthree",
        "four",
    ]
    sent = await _private_chat(tmp_path, runner, texts, topic=topic)
    resumed = [resume.value if resume else None for _, resume in runner.calls]
    assert resumed[:3] == [None, "s1", old.value]
    notes = [text for text in sent if text.startswith("🆕")]
    assert len(notes) == 1 and notes[0].startswith(UPDATED)
    assert "resume line" in notes[0]
    (entry,) = json.loads(path.read_text())[chats].values()
    assert set(entry["sessions"]) == {"antigravity@mine", "antigravity@other@dev"}


@pytest.mark.anyio
@pytest.mark.parametrize("topic", [False, True])
async def test_1935_two_projects_starting_at_once_are_told_once(
    tmp_path: Path, topic: bool
) -> None:
    """Both asked before either had saved its session over the old entry."""
    from untether.telegram.loop import ResumeResolver

    config = tmp_path / "untether.toml"
    path = (resolve_state_path if topic else resolve_sessions_path)(config)
    make: Any = TopicStateStore if topic else ChatSessionStore
    store = make(path)
    keys = [(123, 77), (123, 78)] if topic else [(123, None), (124, None)]
    for key in keys:
        await store.set_session_resume(
            *key, ResumeToken(engine="antigravity", value="s0"), context=HERE
        )
    state = json.loads(path.read_text())
    for entry in state["threads" if topic else "chats"].values():
        entry["sessions"] = {"antigravity": {"resume": "old"}}
    path.write_text(json.dumps(state))
    store = make(path)  # a restart: nothing read before

    async with anyio.create_task_group() as tg:
        resolver = ResumeResolver(
            cfg=make_cfg(FakeTransport()),
            task_group=tg,
            running_tasks={},
            enqueue_resume=None,  # type: ignore[arg-type]
            topic_store=store if topic else None,
            chat_session_store=None if topic else store,
        )
        notes = []
        for key, context in [(k, c) for k in keys for c in (HERE, ELSEWHERE)]:
            note = await resolver.new_session_note(
                chat_session_key=None if topic else key,
                topic_key=key if topic else None,
                engine_for_session="antigravity",
                context=context,
            )
            notes.append(bool(note and note.startswith(UPDATED)))
    assert notes == [True, False, True, False]  # once in each chat (or topic)


class _SessionPerRun(ScriptRunner):
    async def run(self, prompt, resume):
        self._resume_value = f"s{len(self.calls) + 1}"
        async for event in super().run(prompt, resume):
            yield event


async def _private_chat(
    tmp_path: Path, runner: ScriptRunner, texts: list[str], *, topic: bool = False
) -> list[str]:
    """Send *texts* one after the other (in a forum topic, with *topic*); what
    the bot sent back."""
    projects = {}
    for key in ("mine", "other"):
        (tmp_path / key).mkdir()
        projects[key] = ProjectConfig(
            alias=key, path=tmp_path / key, worktrees_dir=Path(".wt")
        )
    transport = FakeTransport()
    cfg = replace(make_cfg(transport, runner), session_mode="chat")
    cfg.runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(projects=projects),
        config_path=tmp_path / "untether.toml",
    )
    if topic:
        cfg = replace(cfg, topics=TelegramTopicsSettings(enabled=True, scope="main"))

    async def poller(_cfg: Any):
        for n, text in enumerate(texts, start=1):
            runs, sends = len(runner.calls), len(transport.send_calls)
            yield TelegramIncomingMessage(
                transport="telegram",
                chat_id=123,
                message_id=n,
                text=text,
                reply_to_message_id=None,
                reply_to_text=None,
                sender_id=123,
                chat_type="supergroup" if topic else "private",
                thread_id=77 if topic else None,
                is_topic_message=topic or None,
                is_forum=topic,
            )
            while len(transport.send_calls) == sends or (
                not text.startswith("/") and len(runner.calls) == runs
            ):
                await anyio.sleep(0.01)
            await anyio.sleep(0.2)  # the run ends and saves its session

    with anyio.fail_after(30):
        await run_main_loop(cfg, poller)
    return [c["message"].text for c in transport.send_calls]


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("topic", [False, True])
async def test_1843_plain_messages_after_ctx_set(
    tmp_path: Path, engine: str, topic: bool
) -> None:
    """A plain message tried to resume the saved session in the new project:
    OpenCode refused every one until /new, Pi lost the first, and agy went on
    working in the old project (#1864)."""
    runner = _SessionPerRun([Return(answer="ok")], engine=engine)
    texts = ["/ctx set mine", "one", "/ctx set other", "two", "three"]
    texts = [*texts, "/ctx set mine", "four"]
    sent = await _private_chat(tmp_path, runner, texts, topic=topic)

    bound = engine in BOUND
    resumed = [resume.value if resume else None for _, resume in runner.calls]
    assert resumed == ([None, None, "s2", "s1"] if bound else [None, "s1", "s1", "s1"])
    notes = [text for text in sent if text.startswith("🆕")]
    assert notes == (
        ["🆕 Started a new session here. Switch back to carry on your session in mine."]
        if bound
        else []
    )


class _RefusedOnce(_SessionPerRun):
    """The second run is refused before the engine starts."""

    async def run(self, prompt, resume):
        if len(self.calls) == 1:
            self.calls.append((prompt, resume))
            yield CompletedEvent(
                engine=self.engine, ok=False, answer="", resume=None, error="not ready"
            )
            return
        async for event in super().run(prompt, resume):
            yield event


@pytest.mark.anyio
@pytest.mark.parametrize("engine", BOUND)
async def test_1864_a_refused_run_announces_no_new_session(
    tmp_path: Path, engine: str
) -> None:
    """Such as Antigravity's /compact with nothing to compact here."""
    runner = _RefusedOnce([Return(answer="ok")], engine=engine)
    texts = ["/ctx set mine", "one", "/ctx set other", "two", "three", "four"]
    sent = await _private_chat(tmp_path, runner, texts)
    assert [r.value if r else None for _, r in runner.calls] == [None, None, None, "s3"]
    (note,) = [n for n, text in enumerate(sent) if text.startswith("🆕")]
    assert note > next(n for n, text in enumerate(sent) if "not ready" in text)


class _PiInOneFolder(_SessionPerRun):
    """Refuses to resume a session outside the folder it started in, as Pi."""

    async def run(self, prompt, resume):
        if resume is not None and get_run_base_dir() != self.home:
            self.calls.append((prompt, resume))
            yield CompletedEvent(
                engine="pi",
                ok=False,
                answer="",
                resume=resume,
                error="pi exited cleanly (rc=0) but produced no events; the session"
                " may have failed to load on resume.\nSession found in different"
                " project: /x",
            )
            return
        self.home = get_run_base_dir()
        async for event in super().run(prompt, resume):
            yield event


@pytest.mark.anyio
async def test_1843_a_refused_line_does_not_forget_the_other_projects_session(
    tmp_path: Path,
) -> None:
    runner = _PiInOneFolder([Return(answer="ok")], engine="pi")
    sent = await _private_chat(
        tmp_path,
        runner,
        [
            *("/ctx set mine", "one", "/ctx set other"),
            f"{runner.format_resume(ResumeToken(engine='pi', value='s1'))}\ntwo",
            *("/ctx set mine", "three"),
        ],
    )
    (card,) = [text for text in sent if "belongs to another project" in text]
    assert "cleared" not in card and "starts a new session" not in card
    assert [r.value if r else None for _, r in runner.calls] == [None, "s1", "s1"]


@pytest.mark.anyio
@pytest.mark.parametrize("engine", BOUND)
@pytest.mark.parametrize("topic", [False, True])
async def test_1935_the_project_used_last_is_the_one_to_switch_back_to(
    tmp_path: Path, engine: str, topic: bool
) -> None:
    """A message into a project's warm process saves no session."""
    path = tmp_path / "state.json"
    store = TopicStateStore(path) if topic else ChatSessionStore(path)
    for n, place in enumerate((HERE, ELSEWHERE)):
        token = ResumeToken(engine=engine, value=f"s{n}")
        await store.set_session_resume(1, 7, token, context=place)
    await store.get_session_resume(1, 7, engine, context=HERE)  # that message
    third = RunContext(project="third")
    assert await store.session_kept_elsewhere(1, 7, engine, third) == HERE
