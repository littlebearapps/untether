"""Tests for ``scripts/remove_worktree.py``.

Every test builds its own repo, bare ``origin`` and HOME under ``tmp_path`` and
runs the script as a subprocess, so no real worktree or Codex helper is touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "remove_worktree.py"

IGNORES = (
    ".venv\n__pycache__\n*.pyc\ndist\ndocs/plans/\n.claude/worktrees/\n.cache/\n"
    ".coverage*\ndocs/reference/changelog.md\n"
)

# A look at every process takes about half a second, so tests without processes
# use an lsof that lists only the script itself. `spawn` switches to the real one.
FAKE_LSOF = "#!/bin/sh\necho p$PPID\n"

# Holds its folder like the real helper: itself plus a `codex` child, which goes
# when the pipe to it closes.
FAKE_HELPER = """\
import os, signal, subprocess, sys, time
{setup}
child = subprocess.Popen(
    ["/opt/bin/codex", "-c", "read x"], executable="/bin/sh", stdin=subprocess.PIPE
)
print("ready", flush=True)
time.sleep(120)
"""


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path.resolve()
        self.main = self.tmp / "main"
        self.origin = self.tmp / "origin.git"
        self.home = self.tmp / "home"
        self.tmpdir = self.tmp / "tmpdir"
        fake_bin = self.tmp / "bin"
        for folder in (self.home, self.tmpdir, fake_bin):
            folder.mkdir()
        (fake_bin / "lsof").write_text(FAKE_LSOF)
        (fake_bin / "lsof").chmod(0o755)
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "HOME": str(self.home),
            "TMPDIR": str(self.tmpdir),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self.git("init", "-q", "--bare", str(self.origin), cwd=self.tmp)
        self.git("init", "-q", "-b", "trunk", str(self.main), cwd=self.tmp)
        self.git("remote", "add", "origin", str(self.origin))
        (self.main / "a.txt").write_text("a\n")
        (self.main / ".gitignore").write_text(IGNORES)
        self.git("add", ".")
        self.git("commit", "-qm", "first")
        self.git("push", "-q", "origin", "trunk")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.main,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def worktree(self, name: str = "wt", *, detach: bool = False) -> Path:
        wt = self.tmp / name
        how = ["--detach"] if detach else ["-b", f"b-{wt.name}"]
        self.git("worktree", "add", "-q", *how, str(wt))
        return wt

    def commit(self, wt: Path, *args: str) -> str:
        with (wt / "a.txt").open("a") as file:
            file.write("changed\n")
        self.git("commit", "-qam", "local work", *args, cwd=wt)
        return self.git("rev-parse", "HEAD", cwd=wt)

    def run(
        self, *paths: Path, cwd: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, paths)],
            cwd=cwd or self.main,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def removes(self, wt: Path) -> str:
        result = self.run(wt)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not wt.exists()
        return result.stdout

    def refuses(self, wt: Path, *reasons: str, **env: str) -> str:
        result = self.run(wt, **env)
        assert result.returncode == 1, result.stdout + result.stderr
        for reason in reasons:
            assert reason in result.stderr
        assert (wt / "a.txt").exists()
        return result.stderr

    def codex_state(self, wt: Path, *jobs: dict, root: Path | None = None) -> None:
        root = root or self.home / ".claude/plugins/data/codex-x/state"
        digest = hashlib.sha256(str(wt).encode()).hexdigest()[:16]
        folder = root / f"{wt.name}-{digest}"
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(json.dumps({"jobs": list(jobs)}))


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


Spawn = Callable[..., "subprocess.Popen[str]"]


@pytest.fixture
def spawn(repo: Repo) -> Iterator[Spawn]:
    """Start a process that prints a line once it is ready; kill it afterwards."""
    # On CI a missing lsof must fail loudly instead of skipping.
    if shutil.which("lsof") is None and not os.environ.get("CI"):
        pytest.skip("lsof is not installed")
    repo.env["PATH"] = os.environ["PATH"]
    started: list[subprocess.Popen[str]] = []

    def start(*argv: str, cwd: Path) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        started.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline() == "ready\n"
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()


@pytest.fixture
def helper(repo: Repo, spawn: Spawn) -> Callable[..., subprocess.Popen[str]]:
    def start(wt: Path, setup: str = "") -> subprocess.Popen[str]:
        script = repo.tmp / "app-server-broker.mjs"
        script.write_text(FAKE_HELPER.format(setup=setup))
        return spawn(sys.executable, str(script), "serve", cwd=wt)

    return start


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


# --- removed ---------------------------------------------------------------


def test_branch_with_local_commits_is_kept(repo: Repo) -> None:
    wt = repo.worktree()
    sha = repo.commit(wt)
    out = repo.removes(wt)
    assert str(wt) in out
    assert "b-wt" in out
    assert sha[:7] in out
    assert repo.git("rev-parse", "b-wt") == sha


def test_harmless_ignored_files_only(repo: Repo) -> None:
    wt = repo.worktree()
    for name in (
        ".venv/lib/x.py",
        "pkg/__pycache__/x.pyc",
        "loose.pyc",
        ".coverage",
        ".coverage.host.1",
        "docs/reference/changelog.md",
    ):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x")
    repo.removes(wt)


def test_stale_index_is_not_a_change(repo: Repo) -> None:
    wt = repo.worktree()
    os.utime(wt / "a.txt", (1, 1))
    repo.removes(wt)


def test_detached_at_a_local_branch_commit(repo: Repo) -> None:
    wt = repo.worktree(detach=True)
    sha = repo.commit(wt)
    repo.git("branch", "saved", sha)
    assert sha[:7] in repo.removes(wt)


def test_detached_at_a_commit_only_in_a_pull_request(repo: Repo) -> None:
    wt = repo.worktree(detach=True)
    repo.commit(wt)  # its parent, also made here, is saved by the same ref
    sha = repo.commit(wt)
    repo.git("push", "-q", "origin", f"{sha}:refs/pull/1/head")
    assert repo.git("for-each-ref", "--contains", sha) == ""
    assert sha[:7] in repo.removes(wt)


@pytest.mark.parametrize(
    "command", [["rebase", "-i"], ["pull", "--rebase=interactive", "."]]
)
def test_amended_and_rebased_branch(repo: Repo, command: list[str]) -> None:
    wt = repo.worktree()
    repo.commit(wt)
    repo.commit(wt, "--amend")
    repo.commit(wt, "--fixup=HEAD")
    repo.git("commit", "-q", "--allow-empty", "-m", "trunk moves on")
    # Folding the fixup in leaves a rebase step that nothing points to.
    repo.env["GIT_SEQUENCE_EDITOR"] = "true"
    repo.git("-c", "rebase.autoSquash=true", *command, "trunk", cwd=wt)
    assert repo.git("rev-list", "--count", "trunk..b-wt") == "1"
    repo.removes(wt)


def test_idle_helper_is_stopped(repo: Repo, helper) -> None:
    wt = repo.worktree()
    proc = helper(wt)
    repo.codex_state(wt, {"status": "completed", "pid": None})
    repo.removes(wt)
    assert proc.wait(timeout=5) == -signal.SIGTERM


def test_helper_job_with_a_dead_pid_is_over(repo: Repo, helper) -> None:
    wt = repo.worktree()
    helper(wt)
    repo.codex_state(
        wt,
        {"status": "running", "pid": _dead_pid()},
        root=repo.tmpdir / "codex-companion",
    )
    repo.removes(wt)


def test_sibling_with_the_same_prefix_does_not_count(repo: Repo, spawn: Spawn) -> None:
    wt, sibling = repo.worktree("wt-1"), repo.worktree("wt-10")
    # The path as an argument does not count either: our own caller has it.
    spawn("sh", "-c", "echo ready; read x", str(wt), cwd=sibling)
    repo.removes(wt)
    assert sibling.exists()


def test_one_bad_path_does_not_stop_the_others(repo: Repo) -> None:
    bad, good = repo.worktree("bad"), repo.worktree("good")
    (bad / "new.txt").write_text("x")
    result = repo.run(bad, good)
    assert result.returncode == 1
    assert "new.txt" in result.stderr
    assert bad.exists()
    assert not good.exists()


# --- list mode -------------------------------------------------------------


def test_list_shows_clear_and_keep_and_removes_nothing(repo: Repo, helper) -> None:
    clear, keep = repo.worktree("one"), repo.worktree("two")
    proc = helper(clear)
    repo.codex_state(clear)
    (keep / "new.txt").write_text("x")
    (keep / "docs/plans").mkdir(parents=True)
    (keep / "docs/plans/note.md").write_text("x")
    result = repo.run()
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert len(lines) == 2  # the main checkout is not listed
    assert lines[0] == f"{clear}: clear"
    assert lines[1].startswith(f"{keep}: keep: ")
    assert "new.txt" in lines[1]
    assert "docs/plans/" in lines[1]
    assert clear.exists()
    assert keep.exists()
    assert proc.poll() is None


# --- refused ---------------------------------------------------------------


def test_refuses_main_checkout(repo: Repo) -> None:
    repo.refuses(repo.main, "main checkout")


def test_refuses_unlisted_folder(repo: Repo) -> None:
    other = repo.tmp / "other"
    other.mkdir()
    (other / "a.txt").write_text("x")
    repo.refuses(other, "not a worktree of this repo")


def test_refuses_locked(repo: Repo) -> None:
    wt = repo.worktree()
    repo.git("worktree", "lock", "--reason", "in use", str(wt))
    repo.refuses(wt, "locked")


def test_refuses_prunable(repo: Repo) -> None:
    wt = repo.worktree()
    (wt / ".git").unlink()
    repo.refuses(wt, "prunable")


def test_refuses_when_run_from_inside(repo: Repo) -> None:
    wt = repo.worktree()
    (wt / "sub").mkdir()
    result = repo.run(wt, cwd=wt / "sub")
    assert result.returncode == 1
    assert "running from inside it" in result.stderr
    assert wt.exists()


def test_refuses_modified_file(repo: Repo) -> None:
    wt = repo.worktree()
    (wt / "a.txt").write_text("edited\n")
    repo.refuses(wt, "uncommitted", "a.txt")


def test_refuses_untracked_file(repo: Repo) -> None:
    wt = repo.worktree()
    (wt / "new.txt").write_text("x")
    repo.refuses(wt, "uncommitted", "new.txt")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_refuses_change_hidden_from_git_status(repo: Repo, flag: str) -> None:
    wt = repo.worktree()
    repo.git("update-index", flag, "a.txt", cwd=wt)
    (wt / "a.txt").write_text("edited\n")
    repo.refuses(wt, "hidden from git status", "a.txt")


@pytest.mark.parametrize(
    "name", ["docs/plans/note.md", "dist/notes.md", ".coverage-notes"]
)
def test_refuses_ignored_file_that_cannot_be_rebuilt(repo: Repo, name: str) -> None:
    wt = repo.worktree()
    (wt / name).parent.mkdir(parents=True, exist_ok=True)
    (wt / name).write_text("x")
    repo.refuses(wt, "ignored", name.removesuffix("note.md").removesuffix("notes.md"))


def test_refuses_when_git_status_fails(repo: Repo) -> None:
    wt = repo.worktree()
    Path(repo.git("rev-parse", "--absolute-git-dir", cwd=wt), "index").write_text("x")
    repo.refuses(wt, "git status failed")


def test_refuses_paused_rebase(repo: Repo) -> None:
    wt = repo.worktree()
    repo.commit(wt)
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("rebase", "-q", "--force-rebase", "--exec", "false", "trunk", cwd=wt)
    assert repo.git("status", "--porcelain", cwd=wt) == ""
    repo.refuses(wt, "paused", "rebase-merge")


@pytest.mark.parametrize(
    "marker",
    [
        "rebase-apply",
        "MERGE_HEAD",
        "MERGE_AUTOSTASH",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_LOG",
        "sequencer",
    ],
)
def test_refuses_other_paused_operations(repo: Repo, marker: str) -> None:
    wt = repo.worktree()
    path = Path(repo.git("rev-parse", "--absolute-git-dir", cwd=wt), marker)
    if marker.isupper():
        path.write_text(repo.git("rev-parse", "HEAD") + "\n")
    else:
        path.mkdir()
    repo.refuses(wt, "paused", marker)


@pytest.mark.parametrize("parent", [".claude/worktrees", ".cache"])
def test_refuses_nested_worktree(repo: Repo, parent: str) -> None:
    wt = repo.worktree()
    nested = repo.worktree(f"wt/{parent}/nested")
    repo.refuses(wt, str(nested))
    assert nested.exists()


def test_refuses_detached_commit_found_nowhere(repo: Repo) -> None:
    wt = repo.worktree(detach=True)
    sha = repo.commit(wt)
    stderr = repo.refuses(wt, f"git branch <name> {sha}")
    assert stderr.count(sha[:8]) == 1


def test_refuses_commit_only_in_the_reflog(repo: Repo) -> None:
    wt = repo.worktree()
    repo.git("checkout", "-q", "--detach", cwd=wt)
    sha = repo.commit(wt)
    repo.git("checkout", "-q", "b-wt", cwd=wt)
    repo.refuses(wt, "only this worktree", f"git branch <name> {sha}")


def test_refuses_conflict_fix_from_an_aborted_rebase(repo: Repo) -> None:
    wt = repo.worktree()
    (wt / "a.txt").write_text("one\n")
    repo.git("commit", "-qam", "one", cwd=wt)
    (wt / "a.txt").write_text("two\n")
    repo.git("commit", "-qam", "two", cwd=wt)
    (repo.main / "a.txt").write_text("trunk\n")
    repo.git("commit", "-qam", "trunk moves on")
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("rebase", "trunk", cwd=wt)
    (wt / "a.txt").write_text("fixed by hand\n")
    repo.git("add", "a.txt", cwd=wt)
    with pytest.raises(subprocess.CalledProcessError):  # stops at the second one
        repo.git("-c", "core.editor=true", "rebase", "--continue", cwd=wt)
    repo.git("rebase", "--abort", cwd=wt)
    repo.refuses(wt, "only this worktree", "git branch <name>")


def test_refuses_commit_on_a_ref_of_this_worktree(repo: Repo) -> None:
    wt = repo.worktree()
    tree = repo.git("rev-parse", "HEAD^{tree}")
    sha = repo.git("commit-tree", "-m", "kept aside", tree)
    repo.git("update-ref", "refs/worktree/aside", sha, cwd=wt)
    repo.refuses(wt, f"git branch <name> {sha}")


def test_looks_at_the_files_last(repo: Repo) -> None:
    """A note written while the slow GitHub check runs must still be seen."""
    wt = repo.worktree(detach=True)
    sha = repo.commit(wt)
    repo.git("push", "-q", "origin", f"{sha}:refs/pull/1/head")
    git = repo.tmp / "bin" / "git"
    git.write_text(
        '#!/bin/sh\n[ "$1" = ls-remote ] && mkdir -p docs/plans '
        f'&& echo x > docs/plans/late.md\nexec {shutil.which("git")} "$@"\n'
    )
    git.chmod(0o755)
    repo.refuses(wt, "docs/plans/")


def test_refuses_detached_when_origin_cannot_be_read(repo: Repo) -> None:
    wt = repo.worktree(detach=True)
    repo.commit(wt)
    repo.origin.rename(repo.tmp / "gone.git")
    repo.refuses(wt, "git ls-remote")


def test_refuses_process_inside(repo: Repo, spawn: Spawn) -> None:
    wt = repo.worktree()
    proc = spawn("sh", "-c", "echo ready; read x", cwd=wt)
    repo.refuses(wt, f"PID {proc.pid}", "read x")
    assert proc.poll() is None


def test_refuses_process_with_only_an_open_file(repo: Repo, spawn: Spawn) -> None:
    wt = repo.worktree()
    code = "import sys; f = open(sys.argv[1]); print('ready', flush=True); input()"
    proc = spawn(sys.executable, "-c", code, str(wt / "a.txt"), cwd=repo.tmp)
    repo.refuses(wt, f"PID {proc.pid}")


def test_refuses_process_started_from_its_venv(repo: Repo, spawn: Spawn) -> None:
    wt = repo.worktree()
    python = wt / ".venv/bin/python"  # a link, so lsof only sees its target
    python.parent.mkdir(parents=True)
    python.symlink_to("/bin/sh")
    proc = spawn(str(python), "-c", "echo ready; read x", cwd=repo.tmp)
    repo.refuses(wt, f"PID {proc.pid}")


@pytest.mark.parametrize("name", ["w\u00e9t", "back\\slash"])
def test_refuses_path_lsof_may_escape(repo: Repo, spawn: Spawn, name: str) -> None:
    wt = repo.tmp / name
    repo.git("worktree", "add", "-q", "-b", "odd-name", str(wt))
    spawn("sh", "-c", "echo ready; read x", cwd=wt)
    repo.refuses(wt, "lsof may escape this path")


def test_refuses_without_lsof(repo: Repo) -> None:
    wt = repo.worktree()
    bin_dir = repo.tmp / "no-lsof"
    bin_dir.mkdir()
    for tool in ("git", "ps"):
        (bin_dir / tool).symlink_to(shutil.which(tool) or tool)
    repo.refuses(wt, "lsof", PATH=str(bin_dir))


@pytest.mark.parametrize(
    ("status", "pid"),
    [("running", os.getpid()), ("running", None), ("queued", os.getpid())],
    ids=["running", "no-pid", "queued"],
)
def test_refuses_helper_with_an_open_job(repo: Repo, helper, status, pid) -> None:
    wt = repo.worktree()
    proc = helper(wt)
    repo.codex_state(wt, {"id": "job-1", "status": status, "pid": pid})
    repo.refuses(wt, "job-1")
    assert proc.poll() is None


def test_refuses_helper_without_state(repo: Repo, helper) -> None:
    wt = repo.worktree()
    proc = helper(wt)
    repo.refuses(wt, "no state.json")
    assert proc.poll() is None


def test_does_not_wait_for_a_pipe_named_like_a_state_file(repo: Repo, helper) -> None:
    """The temp folder may be shared, and reading a pipe would hang."""
    wt = repo.worktree()
    helper(wt)
    root = repo.tmpdir / "codex-companion"
    repo.codex_state(wt, root=root)
    state = next(root.glob("*/state.json"))
    state.unlink()
    os.mkfifo(state)
    repo.refuses(wt, "no state.json")


@pytest.mark.parametrize("content", ["{", '{"jobs": [{}]}'])
def test_refuses_helper_with_malformed_state(repo: Repo, helper, content: str) -> None:
    wt = repo.worktree()
    proc = helper(wt)
    repo.codex_state(wt)
    state = next(repo.home.glob(".claude/plugins/data/*/state/*/state.json"))
    state.write_text(content)
    repo.refuses(wt, "cannot read")
    assert proc.poll() is None


def test_checks_again_after_stopping_the_helper(repo: Repo, helper) -> None:
    wt = repo.worktree()
    # Ignored on purpose: git itself would refuse an untracked file.
    setup = """
def save(*_):
    os.makedirs("docs/plans")
    open("docs/plans/late.md", "w").close()
    sys.exit()
signal.signal(signal.SIGTERM, save)
"""
    helper(wt, setup)
    repo.codex_state(wt)
    repo.refuses(wt, "docs/plans/")
    assert (wt / "docs/plans/late.md").exists()


def test_refuses_when_the_helper_does_not_stop(repo: Repo, helper) -> None:
    wt = repo.worktree()
    proc = helper(wt, "signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    repo.codex_state(wt)
    code = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); import remove_worktree as r;"
        "r.HELPER_STOP_S = 0.5; sys.exit(r.main())"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(SCRIPT.parent), str(wt)],
        cwd=repo.main,
        env=repo.env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert f"did not stop: PID [{proc.pid}]" in result.stderr
    assert (wt / "a.txt").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can delete anything")
def test_says_so_when_git_stops_halfway(repo: Repo) -> None:
    wt = repo.worktree()
    stuck = wt / ".venv/stuck"
    stuck.mkdir(parents=True)
    (stuck / "x").write_text("x")
    stuck.chmod(0o500)
    try:
        result = repo.run(wt)
        assert (stuck / "x").exists()
    finally:
        stuck.chmod(0o700)
    assert result.returncode == 1
    assert "stopped halfway" in result.stderr
    assert "by hand" in result.stderr
    assert "refused" not in result.stderr


def test_process_that_only_mentions_the_helper_is_not_stopped(
    repo: Repo, spawn: Spawn
) -> None:
    wt = repo.worktree()
    repo.codex_state(wt)
    script = "echo ready; read x # app-server-broker.mjs serve"
    proc = spawn("sh", "-c", script, cwd=wt)
    repo.refuses(wt, f"PID {proc.pid}")
    assert proc.poll() is None
