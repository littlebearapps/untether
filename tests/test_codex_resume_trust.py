"""#1866: a resumed Codex exec session has no more access in the run's folder
than a fresh run there: read-only where Codex doesn't trust it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.test_codex_reads import Fake
from untether.model import ActionEvent, ResumeToken, StartedEvent
from untether.runners import codex as codex_mod
from untether.runners import codex_app_server as gate
from untether.runners import codex_reads as reads
from untether.runners.codex import CodexRunner
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.utils.paths import reset_run_base_dir, set_run_base_dir

pytestmark = pytest.mark.anyio

folder_problem = reads.folder_problem  # before conftest's stub
SID = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
RESUME = ResumeToken(engine="codex", value=SID)
LAST = ResumeToken(engine="codex", value="", is_continue=True)


@pytest.fixture
def supported(monkeypatch: pytest.MonkeyPatch) -> None:
    support = gate.AppServerSupport("0.179.0", ())
    monkeypatch.setattr(gate, "codex_app_server_support", lambda _cmd: support)


def _config(set_by: str = "user", **config: Any) -> dict[str, Any]:
    origins = {"sandbox_mode": {"name": {"type": set_by}, "version": "x"}}
    return {"config/read": {"result": {"config": config, "origins": origins}}}


def _level(folder: Path, level: str) -> dict[str, Any]:
    return {str(folder): {"trust_level": level}}


# --- the check itself ---------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "extra_args", "problem"),
    [
        ({"projects": "trusted"}, [], None),
        ({"projects": "untrusted"}, [], "untrusted"),  # explicitly
        ({}, [], "untrusted"),  # not listed
        ({"sandbox_mode": "workspace-write"}, [], None),
        ({"sandbox_mode": "danger-full-access"}, [], None),
        ({"sandbox_mode": "read-only"}, [], "configured"),
        # What the user set decides before trust does.
        ({"projects": "trusted", "sandbox_mode": "read-only"}, [], "configured"),
        ({"projects": "trusted"}, ["--sandbox", "read-only"], "configured"),
        ({"projects": "trusted"}, ["-p", "read"], "configured"),
        ({"sandbox_mode": "read-only"}, ["-p", "write"], None),
        ({}, ["--sandbox", "workspace-write"], None),
        ({}, ["-sworkspace-write"], None),
        ({}, ["--sandbox=read-only"], "configured"),
        ({}, ["--profile", "write"], None),
        ({}, ["-p", "read"], "configured"),
        ({}, ["-p", "missing"], "untrusted"),
        ({}, ["-p", "write", "-c", 'notify=["my_sandbox_mode"]'], None),
        # A profile beats the user's file, not `-c` or a trusted project's.
        (
            {"set_by": "sessionFlags", "sandbox_mode": "read-only"},
            ["-p", "write", "-c", 'sandbox_mode="read-only"'],
            "configured",
        ),
        (
            {"set_by": "project", "sandbox_mode": "read-only"},
            ["-p", "write"],
            "configured",
        ),
    ],
)
async def test_what_a_folder_allows(
    tmp_path: Path,
    supported: None,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    extra_args: list[str],
    problem: str | None,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "write.config.toml").write_text('sandbox_mode = "workspace-write"\n')
    (home / "read.config.toml").write_text('sandbox_mode = "read-only"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    if level := config.get("projects"):
        config = {**config, "projects": _level(tmp_path, level)}
    fake = Fake(tmp_path, override=_config(**config))
    assert await folder_problem(fake.runner(extra_args), str(tmp_path)) == problem


@pytest.mark.parametrize(
    ("scenario", "problem"),
    [
        ({"override": {"config/read": {"error": {"code": 1, "message": "x"}}}}, None),
        ({"override": {"config/read": {"result": {"config": []}}}}, None),
        ({"override": _config(projects=["x"])}, None),
        ({"exit_on": "initialize"}, "exited"),
        ({"hang": True}, "timeout"),
    ],
    ids=["error", "malformed", "malformed projects", "exits", "slow"],
)
async def test_an_unreadable_config_is_read_only(
    tmp_path: Path,
    supported: None,
    monkeypatch: pytest.MonkeyPatch,
    scenario: dict[str, Any],
    problem: str | None,
) -> None:
    monkeypatch.setattr(reads, "RESUME_READ_WAIT_S", 0.5 if problem == "timeout" else 5)
    monkeypatch.setattr(reads, "READ_TIMEOUT_S", 1.0)
    fake = Fake(tmp_path, **scenario)
    started = anyio.current_time()
    found = await folder_problem(fake.runner(), str(tmp_path))
    assert found == (problem or "unreadable")
    assert fake.spawn_count() == 2  # tried once more, no longer than that
    if problem == "timeout":
        assert anyio.current_time() - started < 2


@pytest.mark.parametrize("level", ["trusted", "untrusted"])
@pytest.mark.parametrize("failure", ["slow", "error"])
async def test_one_failed_read_is_not_held_against_the_session(
    tmp_path: Path,
    supported: None,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    level: str,
) -> None:
    monkeypatch.setattr(reads, "RESUME_READ_WAIT_S", 0.5 if failure == "slow" else 5)
    fake = Fake(tmp_path, override=_config(projects=_level(tmp_path, level)))
    read, calls = reads.app_server_read, []

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            if failure == "slow":
                await anyio.sleep(3)
            raise reads.CodexReadError("exited")
        monkeypatch.setattr(reads, "RESUME_READ_WAIT_S", 5)
        return await read(*args, **kwargs)

    monkeypatch.setattr(reads, "app_server_read", flaky)
    found = await folder_problem(fake.runner(), str(tmp_path))
    assert found == (None if level == "trusted" else "untrusted")
    assert len(calls) == 2


async def test_a_codex_too_old_to_ask_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    support = gate.AppServerSupport("0.157.1", ("config/read",))
    monkeypatch.setattr(gate, "codex_app_server_support", lambda _cmd: support)
    fake = Fake(tmp_path)
    assert await folder_problem(fake.runner(), str(tmp_path)) == "unsupported"
    assert fake.spawn_count() == 0


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("how", ["timeout", "killed", "crashed in a shim"])
async def test_a_failed_version_check_is_not_an_old_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: int, how: str
) -> None:
    """It is tried again; read-only is for good."""
    checks: list[bool] = []

    def run(argv: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        if "generate-json-schema" not in argv:
            return subprocess.CompletedProcess(argv, 0, "codex-cli 0.179.0", "")
        checks.append(True)
        if how == "timeout":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=30)
        return subprocess.CompletedProcess(argv, -9 if how == "killed" else 139)

    generate = gate.probe_schema_subset

    def probe(cmd: str) -> dict[str, Any]:
        return generate(cmd) if len(checks) < failures else checks.append(True) or {}

    monkeypatch.setattr(gate, "_run", run)
    monkeypatch.setattr(gate, "_SUPPORT_CACHE", {})
    monkeypatch.setattr(gate, "probe_schema_subset", probe)
    monkeypatch.setattr(gate, "unsupported_methods", lambda _subset: [])
    fake = Fake(tmp_path, override=_config(projects=_level(tmp_path, "trusted")))
    found = await folder_problem(fake.runner(), str(tmp_path))
    assert found == (None if failures == 1 else "error")
    assert len(checks) == 2


def _git(folder: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout and a linked worktree of it, as a branch run has."""
    main, tree = tmp_path / "main", tmp_path / "main" / ".worktrees" / "feat"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "commit", "-q", "--allow-empty", "-m", "x")
    _git(main, "worktree", "add", "-q", str(tree), "-b", "feat")
    return main, tree


@pytest.mark.parametrize("level", ["trusted", "untrusted"])
async def test_a_branch_run_has_its_main_checkouts_trust(
    tmp_path: Path, supported: None, repo: tuple[Path, Path], level: str
) -> None:
    main, tree = repo
    fake = Fake(tmp_path, override=_config(projects=_level(main, level)))
    found = await folder_problem(fake.runner(), str(tree))
    assert found == (None if level == "trusted" else "untrusted")


@pytest.mark.parametrize("forged", ["other checkout", "symlink", "gitdir", "commondir"])
def test_a_forged_worktree_has_no_main_checkout(
    tmp_path: Path, repo: tuple[Path, Path], forged: str
) -> None:
    main, tree = repo
    assert gate.linked_worktree_root(tree) == str(main)
    (tree / "sub").mkdir()
    assert gate.linked_worktree_root(tree / "sub") == str(main)
    git_dir = main / ".git" / "worktrees" / "feat"
    checkout = tree
    if forged == "other checkout":  # points at a trusted repo's worktree
        checkout = tmp_path / "evil"
        checkout.mkdir()
        (checkout / ".git").write_text((tree / ".git").read_text())
    elif forged == "symlink":
        checkout = tmp_path / "evil"
        checkout.mkdir()
        (checkout / ".git").symlink_to(tree / ".git")
    elif forged == "gitdir":
        (git_dir / "gitdir").write_text(str(tmp_path / "elsewhere" / ".git"))
    else:
        (git_dir / "commondir").write_text(str(tmp_path))
    assert gate.linked_worktree_root(checkout) is None
    assert gate.linked_worktree_root(tmp_path) is None  # no repository
    assert gate.linked_worktree_root(main) is None  # its own root


# --- the run ------------------------------------------------------------------


class _Exec:
    """Real runs of a fake ``codex exec``, with the folder checks scripted."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.argv = tmp_path / "argv.json"
        self.cmd = tmp_path / "codex"
        self.cmd.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "sys.stdin.read()\n"
            f"json.dump(sys.argv[1:], open({str(self.argv)!r}, 'w'))\n"
            f"print(json.dumps({{'type': 'thread.started', 'thread_id': {SID!r}}}))\n"
            "print(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {}}))\n"
        )
        self.cmd.chmod(0o755)
        self.checks: list[str] = []
        self.problems: dict[str, str] = {}

        async def check(_runner: Any, cwd: str) -> str | None:
            self.checks.append(cwd)
            return self.problems.get(cwd)

        monkeypatch.setattr(reads, "folder_problem", check)
        monkeypatch.setattr(codex_mod, "_READ_ONLY_THREADS", set())

    async def run(
        self, folder: Path, resume: ResumeToken | None = RESUME, mode: str | None = None
    ) -> tuple[bool, list[str]]:
        """(read-only flag given, ⚠️ rows)."""
        folder.mkdir(exist_ok=True)
        runner = CodexRunner(codex_cmd=str(self.cmd), extra_args=[])
        token = set_run_base_dir(folder)
        try:
            with apply_run_options(EngineRunOptions(permission_mode=mode)):
                events = [e async for e in runner.run("hi", resume)]
        finally:
            reset_run_base_dir(token)
        argv = json.loads(self.argv.read_text())
        flagged = "--sandbox" in argv
        if flagged:
            at = argv.index("--sandbox")
            assert argv[at + 1 : at + 4] == [
                "read-only",
                "-c",
                'approval_policy="never"',
            ]
            assert resume is None or at < argv.index("resume")
        rows = [
            e.action.title
            for e in events
            if isinstance(e, ActionEvent) and e.action.id == "codex.read_only_thread"
        ]
        assert isinstance(events[0], StartedEvent)
        assert all(len(row) <= 300 for row in rows)
        # #1551: the row goes with the progress card, so the final says it too.
        assert (events[-1].usage or {}).get("session_notes") == (rows or None)
        return flagged, rows


@pytest.fixture
def execs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Exec:
    return _Exec(tmp_path, monkeypatch)


@pytest.mark.parametrize("resume", [RESUME, LAST], ids=["resume", "continue"])
async def test_a_session_moved_to_an_untrusted_folder_is_read_only(
    tmp_path: Path, execs: _Exec, resume: ResumeToken
) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    execs.problems[str(b)] = "untrusted"
    assert await execs.run(a) == (False, [])
    flagged, (row,) = await execs.run(b, resume)
    assert flagged and "doesn't trust this project" in row and "/new" in row
    assert "Safe" not in row
    # Said once, applied every time, read once by id.
    assert await execs.run(b, resume) == (True, [])
    assert execs.checks == [str(a), str(b)] + ([str(b)] if resume is LAST else [])
    # Back in A the session is still read-only: Codex keeps it, a row says so.
    flagged, (row,) = await execs.run(a)
    assert not flagged and "stays read-only here" in row and "Safe" not in row
    assert await execs.run(a) == (False, [])


@pytest.mark.parametrize(
    ("problem", "why"),
    [
        ("timeout", "took too long"),
        ("unsupported", "0.169.0 or newer"),
        ("error", "reading its config failed"),
        ("configured", "Your Codex settings"),
    ],
)
async def test_the_row_says_why_the_trust_is_unknown(
    tmp_path: Path, execs: _Exec, problem: str, why: str
) -> None:
    execs.problems[str(tmp_path / "a")] = problem
    flagged, (row,) = await execs.run(tmp_path / "a")
    assert flagged and why in row and "doesn't trust" not in row and "/new" in row


async def test_safe_and_fresh_runs_need_no_check(tmp_path: Path, execs: _Exec) -> None:
    a = tmp_path / "a"
    execs.problems[str(a)] = "untrusted"
    assert await execs.run(a, None) == (False, [])
    assert await execs.run(a, mode="safe") == (True, [])
    assert execs.checks == []


async def test_trust_revoked_between_two_messages(tmp_path: Path, execs: _Exec) -> None:
    """A session that may write is checked before every message."""
    a = tmp_path / "a"
    assert await execs.run(a) == (False, [])
    assert await execs.run(a) == (False, [])
    execs.problems[str(a)] = "untrusted"
    flagged, rows = await execs.run(a)
    assert flagged and len(rows) == 1
    assert await execs.run(a) == (True, [])
    assert len(execs.checks) == 3


async def test_a_link_out_of_a_trusted_repo_is_not_trusted(
    tmp_path: Path, execs: _Exec, supported: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex works in the folder behind the link, so that one is checked."""
    trusted, outside = tmp_path / "trusted", tmp_path / "outside"
    trusted.mkdir()
    outside.mkdir()
    _git(trusted, "init", "-q")
    (trusted / "link").symlink_to(outside)
    fake = Fake(tmp_path, override=_config(projects=_level(trusted, "trusted")))
    monkeypatch.setattr(
        reads, "folder_problem", lambda _runner, cwd: folder_problem(fake.runner(), cwd)
    )
    assert await execs.run(trusted) == (False, [])
    flagged, (row,) = await execs.run(trusted / "link")
    assert flagged and "doesn't trust this project" in row
    assert f"--cd={outside.resolve()}" in json.loads(execs.argv.read_text())
