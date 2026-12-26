from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.telegram_fakes import FakeTransport, _make_router, make_cfg
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.model import ResumeToken
from untether.runners.mock import Return, ScriptRunner
from untether.telegram.chat_sessions import ChatSessionStore
from untether.telegram.loop import run_main_loop
from untether.telegram.topic_state import TopicStateStore
from untether.telegram.types import TelegramIncomingMessage
from untether.transport_runtime import TransportRuntime

ENGINES = ("claude", "codex", "antigravity", "opencode", "pi")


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

HERE, THERE = RunContext(project="mine"), RunContext(project="other", branch="dev")


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("topic", [False, True])
async def test_1843_saved_session_per_project_where_it_is_bound_to_one(
    tmp_path: Path, engine: str, topic: bool
) -> None:
    path = tmp_path / "state.json"
    store = TopicStateStore(path) if topic else ChatSessionStore(path)
    bound = engine in ("opencode", "pi")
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
    assert await store.clear_engine_session(1, 7, engine, resume="s2")
    assert await store.get_session_resume(1, 7, engine, context=THERE) is None
    assert not await store.clear_engine_session(1, 7, engine, resume="gone")
    kept = await store.get_session_resume(1, 7, engine, context=HERE)
    assert kept == (first if bound else None)
    await store.clear_sessions(1, 7)
    assert await store.session_kept_elsewhere(1, 7, engine, THERE) is None


@pytest.mark.anyio
async def test_1843_session_saved_before_the_update_is_still_found(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        '{"version":1,"chats":{"1:chat":{"sessions":{"pi":{"resume":"old"}}}}}'
    )
    store = ChatSessionStore(path)
    old = await store.get_session_resume(1, None, "pi", context=HERE)
    assert old == ResumeToken(engine="pi", value="old")
    await store.set_session_resume(1, None, old, context=HERE)
    assert await store.get_session_resume(1, None, "pi", context=THERE) is None


class _SessionPerRun(ScriptRunner):
    async def run(self, prompt, resume):
        self._resume_value = f"s{len(self.calls) + 1}"
        async for event in super().run(prompt, resume):
            yield event


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ENGINES)
async def test_1843_plain_messages_after_ctx_set(tmp_path: Path, engine: str) -> None:
    """A plain message tried to resume the saved session in the new project:
    OpenCode refused every one until /new, and Pi lost the first."""
    projects = {}
    for key in ("mine", "other"):
        (tmp_path / key).mkdir()
        projects[key] = ProjectConfig(
            alias=key, path=tmp_path / key, worktrees_dir=Path(".wt")
        )
    runner = _SessionPerRun([Return(answer="ok")], engine=engine)
    transport = FakeTransport()
    cfg = replace(make_cfg(transport, runner), session_mode="chat")
    cfg.runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(projects=projects),
        config_path=tmp_path / "untether.toml",
    )

    async def poller(_cfg: Any):
        texts = ["/ctx set mine", "one", "/ctx set other", "two", "three"]
        for n, text in enumerate([*texts, "/ctx set mine", "four"], start=1):
            runs, sends = len(runner.calls), len(transport.send_calls)
            yield TelegramIncomingMessage(
                transport="telegram",
                chat_id=123,
                message_id=n,
                text=text,
                reply_to_message_id=None,
                reply_to_text=None,
                sender_id=123,
                chat_type="private",
            )
            while len(transport.send_calls) == sends or (
                not text.startswith("/") and len(runner.calls) == runs
            ):
                await anyio.sleep(0.01)
            await anyio.sleep(0.2)  # the run ends and saves its session

    with anyio.fail_after(30):
        await run_main_loop(cfg, poller)

    bound = engine in ("opencode", "pi")
    resumed = [resume.value if resume else None for _, resume in runner.calls]
    assert resumed == ([None, None, "s2", "s1"] if bound else [None, "s1", "s1", "s1"])
    notes = [c["message"].text for c in transport.send_calls]
    notes = [text for text in notes if text.startswith("🆕")]
    assert notes == (
        ["🆕 Started a new session here. Switch back to carry on your session in mine."]
        if bound
        else []
    )
