"""#1864: agy keeps working in the folder a conversation started in, whatever
folder it is resumed from (agy 1.6.4), and ``init`` names the new one. So
Untether remembers where each one started, and starts nothing elsewhere."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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


def test_store_is_capped_and_survives_a_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(antigravity_state, "_MAX_FOLDERS", 2)
    path = tmp_path / FOLDERS_FILENAME
    for raw in ("not json", '{"conversations": {"c0": {"folder": 5}, "c1": "x"}}'):
        path.write_text(raw)
        assert FolderStore(path).get("c0") is None
        assert FolderStore(path).get("c1") is None
    for n in range(3):
        FolderStore(path).note(f"c{n}", f"/f{n}", "p", None)
    store: Any = FolderStore(path)
    assert [store.get(f"c{n}") for n in range(3)] == [
        None,
        ("/f1", "p", None),
        ("/f2", "p", None),
    ]
