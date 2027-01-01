#!/usr/bin/env python3
"""Remove finished git worktrees without losing anything; branches are always kept.

Usage:
  remove_worktree.py            list every linked worktree as `clear` or `keep: <reasons>`
  remove_worktree.py PATH...    check each worktree, then remove it

Run it from another checkout of the same repo. An idle Codex helper (the Claude
Code plugin leaves one behind per folder) is stopped first.

Exit codes:
  0 = listed, or every worktree was removed
  1 = at least one was refused (reasons on stderr)
  2 = usage error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from fnmatch import fnmatchcase
from pathlib import Path

# Ignored files that can be rebuilt. `git worktree remove` deletes ignored files
# without a word, so any other ignored file is a reason to keep the worktree.
# These folders are not opened: whatever sits in them counts as rebuildable.
HARMLESS = (
    ".venv",
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".ruff_cache",
    ".coverage",
    ".coverage.*",
    "*.egg-info",
    ".cache",
    ".uv-cache",
    "uv-cache",
    "_site",
    ".plainspoken",
)
HARMLESS_PATHS = ("docs/reference/changelog.md",)
# Git keeps these per worktree while an operation is paused, sometimes with an
# autostash that nothing else points to.
PAUSED = (
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "MERGE_AUTOSTASH",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "sequencer",
)
# Reflog subjects of commits made here. The steps of a rebase are left out, also
# under `pull --rebase`: they are copies, and every squash or fixup orphans some.
MADE_HERE = re.compile(
    r"(?!pull.* \([a-z]+\): )(commit|cherry-pick|revert|am|merge|pull)\b"
)
TIMEOUT_S = 60
HELPER_STOP_S = 10


class CheckError(Exception):
    """A check could not be done, which counts as a reason to keep the worktree."""


class HalfRemovedError(CheckError):
    """Git deleted part of the worktree and then gave up."""


def run(
    *cmd: str,
    cwd: str | None = None,
    stdin: str = "",
    check: bool = True,
    timeout: float | None = TIMEOUT_S,
) -> str:
    label = " ".join(cmd[:2])
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"{label} failed: {exc}") from exc
    if check and result.returncode:
        raise CheckError(f"{label} failed: {result.stderr.strip()}")
    return result.stdout


def is_inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def some(names: list[str]) -> str:
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def list_worktrees() -> list[dict[str, str]]:
    """Every worktree of this repo, main checkout first, with its real path."""
    output = run("git", "worktree", "list", "--porcelain", "-z")
    worktrees = []
    for record in output.split("\0\0"):
        if record:
            fields = [field.partition(" ") for field in record.split("\0")]
            worktrees.append({key: value for key, _, value in fields})
    for entry in worktrees:
        entry["worktree"] = os.path.realpath(entry["worktree"])
    return worktrees


# --- files -----------------------------------------------------------------


def is_harmless(name: str) -> bool:
    return name in HARMLESS_PATHS or any(
        fnmatchcase(part, pattern) for part in name.split("/") for pattern in HARMLESS
    )


def check_files(wt: str) -> list[str]:
    status = run(
        "git",
        "status",
        "--porcelain",
        "-z",
        "--no-renames",  # a rename would add a second, unmarked name to the output
        "--untracked-files=normal",
        "--ignored=matching",
        cwd=wt,
    )
    entries = [entry for entry in status.split("\0") if entry]
    changed = [entry[3:] for entry in entries if not entry.startswith("!!")]
    ignored = [entry[3:] for entry in entries if entry.startswith("!!")]
    precious = [name for name in ignored if not is_harmless(name)]
    # Lower case is assume-unchanged, S is skip-worktree: git reports no edits to
    # these files, and `git worktree remove` deletes them.
    tracked = run("git", "ls-files", "-v", "-z", cwd=wt).split("\0")
    hidden = [line[2:] for line in tracked if line[:1].islower() or line[:1] == "S"]
    reasons = []
    if changed:
        reasons.append(f"uncommitted: {some(changed)}")
    if precious:
        reasons.append(f"ignored files that would be deleted: {some(precious)}")
    if hidden:
        reasons.append(f"hidden from git status: {some(hidden)}")
    return reasons


def check_paused(wt: str) -> list[str]:
    git_dir = run("git", "rev-parse", "--absolute-git-dir", cwd=wt).rstrip("\n")
    found = [name for name in PAUSED if os.path.exists(os.path.join(git_dir, name))]
    return [f"paused git operation: {some(found)}"] if found else []


def check_reflog(wt: str, head: str) -> list[str]:
    """Commits that only this worktree's own reflog or refs still know."""
    log = run("git", "log", "-g", "--format=%H%x00%gs", "HEAD", cwd=wt)
    entries = [line.partition("\0") for line in log.splitlines()]
    made = run(
        "git", "for-each-ref", "--format=%(objectname)", "refs/worktree", cwd=wt
    ).split()
    aborted = False
    for sha, _, subject in entries:  # newest first, so a rebase's end comes first
        if subject.startswith("rebase (abort)"):
            aborted = True
        elif "(start)" in subject or "(finish)" in subject:
            aborted = False
        # A conflict fixed in a rebase that was then given up is in no branch.
        by_hand = aborted and subject.startswith("rebase (continue)")
        if by_hand or MADE_HERE.match(subject):
            made.append(sha)
    if not made:
        return []
    # A branch's reflog outlives the worktree; HEAD itself is up to check_commit.
    kept = run("git", "log", "-g", "--branches", "--format=^%H", cwd=wt)
    refs = ("--not", "--branches", "--tags", "--remotes")
    lost = run(
        "git",
        "rev-list",
        "--ignore-missing",
        "--stdin",
        *refs,
        cwd=wt,
        stdin="\n".join([*made, f"^{head}", kept]),
    ).split()
    lost = [sha for sha in dict.fromkeys(made) if sha in lost]
    if not lost:
        return []
    fix = f"git branch <name> {lost[0]}"
    return [f"commits only this worktree still knows: {some(lost)}; keep with: {fix}"]


def check_commit(wt: str, sha: str) -> list[str]:
    """A detached commit must be on a local branch or on GitHub."""
    if run("git", "for-each-ref", "--contains", sha, "--count=1", "refs/heads", cwd=wt):
        return []
    remote = run(
        "git", "ls-remote", "origin", "refs/heads/*", "refs/pull/*/head", cwd=wt
    )
    if not remote:
        raise CheckError("git ls-remote found no branches on origin")
    known = "".join(f"^{line.split()[0]}\n" for line in remote.splitlines())
    if run(
        "git", "rev-list", "-1", "--ignore-missing", "--stdin", sha, cwd=wt, stdin=known
    ):
        return [f"commit is on no branch; keep it with: git branch <name> {sha}"]
    return []


# --- processes -------------------------------------------------------------


class Processes:
    """One look at this user's processes and the files they hold.

    shortcut: other users' processes are not seen; run lsof as root if a worktree
    is ever shared between accounts.
    """

    def __init__(self) -> None:
        # lsof exits 1 for harmless reasons, so finding ourselves is the proof.
        output = run("lsof", "-nPw", "-u", str(os.getuid()), "-F", "pn", check=False)
        self.files: dict[int, list[str]] = {}
        for line in output.splitlines():
            if line.startswith("p"):
                names = self.files.setdefault(int(line[1:]), [])
            elif line.startswith("n"):
                names.append(line[1:])
        if os.getpid() not in self.files:
            raise CheckError("lsof did not list this process")
        # -ww: macOS cuts the command at the terminal width without it.
        self.parent: dict[int, int] = {}
        self.command: dict[int, str] = {}
        for line in run("ps", "-axww", "-o", "pid=,ppid=,command=").splitlines():
            pid, ppid, *command = line.split(None, 2)
            self.parent[int(pid)] = int(ppid)
            self.command[int(pid)] = "".join(command)

    def holders(self, wt: str) -> list[int]:
        return [
            pid
            for pid, names in self.files.items()
            # The python of a .venv is a link, so only the command shows it. Just
            # its start counts: our own caller has the path as an argument.
            if any(is_inside(name, wt) for name in [*names, self.command.get(pid, "")])
        ]

    def helpers(self, wt: str) -> list[int]:
        # Matched by position, not anywhere in the command: a shell or grep that
        # only mentions the helper must never be stopped.
        found = []
        for pid in self.holders(wt):
            script, action = (self.command.get(pid, "").split() + [""] * 3)[1:3]
            if (
                os.path.basename(script) == "app-server-broker.mjs"
                and action == "serve"
            ):
                found.append(pid)
        return found

    def is_helper_child(self, pid: int, helpers: list[int]) -> bool:
        argv = self.command.get(pid, "").split()
        if not argv or not os.path.basename(argv[0]).startswith("codex"):
            return False
        while pid > 1:
            pid = self.parent.get(pid, 0)
            if pid in helpers:
                return True
        return False


def is_alive(pid: object) -> bool:
    """False only for a PID that is certainly gone."""
    if not isinstance(pid, int):
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def check_helper_jobs(wt: str) -> list[str]:
    """The Codex plugin names its state folder after a hash of the real path."""
    pattern = f"*-{hashlib.sha256(os.fsencode(wt)).hexdigest()[:16]}/state.json"
    plugin_data = Path.home() / ".claude" / "plugins" / "data"
    companion = Path(tempfile.gettempdir()) / "codex-companion"
    found = [*plugin_data.glob(f"*/state/{pattern}"), *companion.glob(pattern)]
    # The temp folder may be shared: reading a pipe planted there would hang.
    states = [path for path in found if path.is_file()]
    if not states:
        return ["a Codex helper is running but has no state.json to check"]
    reasons = []
    for state in states:
        try:
            # A job can say "running" long after its process died.
            reasons += [
                f"Codex job {job.get('id')} is {job['status']}"
                for job in json.loads(state.read_text())["jobs"]
                if job["status"] in ("queued", "running") and is_alive(job.get("pid"))
            ]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CheckError(f"cannot read {state}: {exc!r}") from exc
    return reasons


def check_processes(wt: str, processes: Processes | CheckError) -> list[str]:
    if isinstance(processes, CheckError):
        raise processes
    if not (wt.isascii() and wt.isprintable()) or "\\" in wt:
        raise CheckError("lsof may escape this path, so its processes cannot be found")
    helpers = processes.helpers(wt)
    return [
        f"in use by PID {pid} ({processes.command.get(pid, 'already gone')[:80]})"
        for pid in processes.holders(wt)
        if pid not in helpers and not processes.is_helper_child(pid, helpers)
    ]


# --- main ------------------------------------------------------------------


def look_at_processes() -> Processes | CheckError:
    try:
        return Processes()
    except CheckError as exc:
        return exc


def attempt(check: Callable[..., list[str]], *args: object) -> list[str]:
    """A check that fails is itself a reason, and the other checks still run."""
    try:
        return check(*args)
    except CheckError as exc:
        return [str(exc)]


def check(
    wt: str, worktrees: list[dict[str, str]], processes: Processes | CheckError
) -> tuple[list[str], list[int]]:
    """Reasons to keep the worktree, and the Codex helpers to stop if there are none."""
    paths = [entry["worktree"] for entry in worktrees]
    if wt not in paths:
        return ["not a worktree of this repo"], []
    if wt == paths[0]:
        return ["this is the main checkout"], []
    entry = worktrees[paths.index(wt)]
    if "prunable" in entry:
        return [f"prunable: {entry['prunable']}"], []

    reasons = []
    if "locked" in entry:
        reasons.append(f"locked: {entry['locked'] or 'no reason given'}")
    if is_inside(os.path.realpath(os.getcwd()), wt):
        reasons.append("this script is running from inside it")
    nested = [path for path in paths if path != wt and is_inside(path, wt)]
    reasons += [f"contains the worktree {path}" for path in nested]
    reasons += attempt(check_paused, wt)
    reasons += attempt(check_reflog, wt, entry["HEAD"])
    if "detached" in entry:
        reasons += attempt(check_commit, wt, entry["HEAD"])
    reasons += attempt(check_processes, wt, processes)
    helpers = [] if isinstance(processes, CheckError) else processes.helpers(wt)
    if helpers:
        reasons += attempt(check_helper_jobs, wt)
    # Last, so that a file written during the slower checks is still seen.
    reasons += attempt(check_files, wt)
    return reasons, helpers


def stop_helpers(wt: str, helpers: list[int]) -> None:
    for pid in helpers:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + HELPER_STOP_S
    while Processes().holders(wt) and time.monotonic() < deadline:
        time.sleep(0.2)


def remove(wt: str) -> str:
    """Remove one worktree and say what was kept, or raise with every reason."""
    worktrees = list_worktrees()
    reasons, helpers = check(wt, worktrees, look_at_processes())
    if helpers and not reasons:
        stop_helpers(wt, helpers)
        worktrees = list_worktrees()
        reasons, helpers = check(wt, worktrees, look_at_processes())
        if helpers:
            reasons.append(f"the Codex helper did not stop: PID {helpers}")
    if reasons:
        raise CheckError("; ".join(reasons))
    entry = next(entry for entry in worktrees if entry["worktree"] == wt)
    # No timeout: stopping halfway would leave half a folder.
    try:
        run("git", "worktree", "remove", wt, timeout=None)
    except CheckError as exc:
        if any(entry["worktree"] == wt for entry in list_worktrees()):
            raise
        raise HalfRemovedError(
            f"git stopped halfway ({exc}). Everything that was checked is committed "
            "or can be rebuilt; delete the rest of the folder by hand"
        ) from exc
    branch = entry.get("branch", "").removeprefix("refs/heads/")
    kept = f"branch {branch}" if branch else "detached commit"
    return f"removed {wt} (kept {kept} at {entry['HEAD'][:8]})"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="List finished git worktrees, or remove them without losing work."
    )
    parser.add_argument("path", nargs="*", help="worktree to remove; none lists them")
    args = parser.parse_args()
    # Do not refresh the index of a worktree somebody may be working in.
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")

    if not args.path:
        try:
            worktrees = list_worktrees()
        except CheckError as exc:
            print(exc, file=sys.stderr)
            return 1
        processes = look_at_processes()
        for entry in worktrees[1:]:
            reasons, _ = check(entry["worktree"], worktrees, processes)
            verdict = f"keep: {'; '.join(reasons)}" if reasons else "clear"
            print(f"{entry['worktree']}: {verdict}")
        return 0

    refused = False
    for path in args.path:
        try:
            print(remove(os.path.realpath(path)))
        except CheckError as exc:
            verdict = "half removed" if isinstance(exc, HalfRemovedError) else "refused"
            print(f"{verdict} {path}: {exc}", file=sys.stderr)
            refused = True
    return int(refused)


if __name__ == "__main__":
    sys.exit(main())
