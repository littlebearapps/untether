"""#1864: agy keeps working in the folder a conversation started in, whatever
folder it is resumed from (agy 1.6.4), and ``init`` names the new one. So
Untether remembers where each one started, and starts nothing elsewhere."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_antigravity_continue import (
    CONV,
    ENGINE,
    FAKE_AGY,
    _write,
    cache,  # noqa: F401
    record,  # noqa: F401
)
from untether.context import RunContext
from untether.model import CompletedEvent, ResumeToken
from untether.runner import PRESPAWN_BLOCKED_KEY
from untether.runner_bridge import _RESUME_FAILURE_RE, _plain_prespawn_refusal
from untether.runners import antigravity as agy
from untether.runners.antigravity import AntigravityRunner
from untether.utils import antigravity_state
from untether.utils.antigravity_state import FOLDERS_FILENAME, FolderStore
from untether.utils.paths import (
    reset_run_base_dir,
    reset_run_context,
    set_run_base_dir,
    set_run_context,
)

pytestmark = pytest.mark.anyio

A, A_DEV = RunContext(project="a"), RunContext(project="a", branch="dev")
B = RunContext(project="b")
LINE = ResumeToken(engine=ENGINE, value=CONV)


async def _run(
    tmp_path: Path,
    context: RunContext,
    resume: ResumeToken | None = None,
    *,
    folder: str | None = None,
    live: bool = False,
) -> CompletedEvent:
    """One message in *context*'s folder, by a new runner (Untether restarted
    in between)."""
    base = tmp_path / (folder or f"{context.project}-{context.branch}")
    base.mkdir(exist_ok=True)
    runner = AntigravityRunner(
        antigravity_cmd=str(FAKE_AGY),
        live_sessions=live,
        config_path=tmp_path / "untether.toml",
    )
    tokens = set_run_base_dir(base), set_run_context(context)
    try:
        events = [evt async for evt in runner.run("hello", resume)]
    finally:
        reset_run_base_dir(tokens[0])
        reset_run_context(tokens[1])
    done = events[-1]
    assert isinstance(done, CompletedEvent)
    return done


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    ("home", "chat", "place", "line_works"),
    [
        (A, B, "/a,", True),
        (A_DEV, B, "/a @dev,", True),
        (A_DEV, A, "/a @dev,", True),
        # ``/a`` alone would keep the chat's branch.
        (A, A_DEV, "/a,", False),
    ],
)
async def test_resume_line_of_another_folder_starts_nothing(
    tmp_path: Path,
    record: Path,  # noqa: F811
    home: RunContext,
    chat: RunContext,
    place: str,
    line_works: bool,
    live: bool,
) -> None:
    assert (await _run(tmp_path, home)).ok
    record.unlink()
    done = await _run(tmp_path, chat, LINE, live=live)
    assert not record.exists(), "agy was started"
    assert not done.ok and done.error is not None
    assert f"belongs to {place}" in done.error
    assert ("the resume line in one message" in done.error) is line_works
    assert _plain_prespawn_refusal(done.usage) == "session_other_project"
    assert not _RESUME_FAILURE_RE.search(done.error)  # the saved one is kept
    # Back where it started, it goes on; the refusal hasn't moved it.
    assert (await _run(tmp_path, home, LINE)).ok
    assert f"--conversation={CONV}" in json.loads(record.read_text())["argv"]


async def test_continue_of_a_conversation_from_another_folder_starts_nothing(
    tmp_path: Path,
    record: Path,  # noqa: F811
    cache: Path,  # noqa: F811
) -> None:
    """agy lists it for the folder it was last run from, once that isn't where
    it works."""
    await _run(tmp_path, A)
    record.unlink()
    _write(cache, {str(tmp_path / "b-None"): CONV})
    done = await _run(
        tmp_path, B, ResumeToken(engine=ENGINE, value="", is_continue=True)
    )
    assert not record.exists(), "agy was started"
    assert done.error == agy.CONTINUE_SHARED_TEXT and done.resume is None
    assert done.usage == {PRESPAWN_BLOCKED_KEY: agy.CONTINUE_BLOCK}


async def test_project_with_a_new_path_asks_for_new(
    tmp_path: Path,
    record: Path,  # noqa: F811
) -> None:
    await _run(tmp_path, A)
    record.unlink()
    done = await _run(tmp_path, A, LINE, folder="moved")
    assert not record.exists(), "agy was started"
    assert done.error == agy.FOLDER_CHANGED_TEXT


async def test_conversation_from_before_the_update_is_resumed(
    tmp_path: Path,
    record: Path,  # noqa: F811
) -> None:
    """Nobody knows where it started, and the run doesn't claim it."""
    assert (await _run(tmp_path, B, LINE)).ok
    assert record.exists()
    assert FolderStore(tmp_path / FOLDERS_FILENAME).get(CONV) is None


def _known(path: Path, *ids: str) -> list[bool]:
    return [FolderStore(path).get(cid) is not None for cid in ids]


def test_store_drops_the_oldest_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the order they started in, not that of their ids."""
    monkeypatch.setattr(antigravity_state, "_MAX_FOLDERS", 2)
    path = tmp_path / FOLDERS_FILENAME
    for cid in ("z", "a", "b"):
        FolderStore(path).note(cid, f"/{cid}", "p", None)
    assert _known(path, "z", "a", "b") == [False, True, True]
    assert FolderStore(path).get("b") == ("/b", "p", None)
    assert path.stat().st_mode & 0o777 == 0o600


def test_store_keeps_records_it_cannot_read_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / FOLDERS_FILENAME
    store = FolderStore(path)
    store.note("old", "/a", "p", None)
    before, read = path.read_bytes(), Path.read_bytes

    def fail(self: Path) -> bytes:
        if self == path:
            raise OSError(24, "Too many open files")
        return read(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail)
        store.note("new", "/b", "p", None)
        assert store.get("new") == ("/b", "p", None)
        with pytest.raises(OSError, match="Too many"):  # not the same as unknown
            store.get("old")
    assert path.read_bytes() == before
    store.note("newer", "/c", "p", None)
    assert _known(path, "old", "new", "newer") == [True, True, True]


def test_store_caps_what_it_could_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(antigravity_state, "_MAX_FOLDERS", 2)
    path = tmp_path / FOLDERS_FILENAME
    path.mkdir()  # reading and writing it fail
    store = FolderStore(path)
    for cid in ("a", "b", "c"):
        store.note(cid, f"/{cid}", "p", None)
    assert list(store._unsaved) == ["b", "c"]


def test_a_reload_keeps_what_could_not_be_written(tmp_path: Path) -> None:
    """The runner that replaces this one sees the record, and writes it."""
    path = tmp_path / FOLDERS_FILENAME
    path.mkdir()  # writing it fails
    FolderStore(path).note("a", "/a", "p", None)
    after_reload = FolderStore(path)
    assert after_reload.get("a") == ("/a", "p", None)
    path.rmdir()
    after_reload.note("b", "/b", "p", None)
    antigravity_state._UNSAVED_FOLDERS.clear()  # a restart
    assert _known(path, "a", "b") == [True, True]


async def test_resume_with_an_unreadable_record_starts_nothing(
    tmp_path: Path,
    record: Path,  # noqa: F811
) -> None:
    path = tmp_path / FOLDERS_FILENAME
    path.mkdir()
    done = await _run(tmp_path, B, LINE)
    assert not record.exists(), "agy was started"
    assert done.error == agy.FOLDER_UNKNOWN_TEXT and done.resume == LINE
    assert _plain_prespawn_refusal(done.usage) == "session_other_project"
    assert not _RESUME_FAILURE_RE.search(done.error)
    assert (await _run(tmp_path, B)).ok  # a new conversation isn't held up
    path.rmdir()
    assert (await _run(tmp_path, B, LINE)).ok


@pytest.mark.parametrize("raw", ["not json", "[]", '{"conversations": []}'])
def test_store_moves_a_broken_file_aside(tmp_path: Path, raw: str) -> None:
    path = tmp_path / FOLDERS_FILENAME
    path.write_text(raw)
    FolderStore(path).note("new", "/b", "p", None)
    assert _known(path, "new") == [True]
    assert path.with_name(f"{path.name}.corrupt").read_text() == raw


def test_store_ignores_a_broken_record(tmp_path: Path) -> None:
    path = tmp_path / FOLDERS_FILENAME
    path.write_text('{"conversations": {"c0": {"folder": 5}, "c1": "x"}}')
    assert _known(path, "c0", "c1") == [False, False]
