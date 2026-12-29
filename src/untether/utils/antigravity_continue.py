"""Which conversation ``/continue`` resumes for one project directory (#1039).

agy's ``--continue`` resumes the most recent conversation of the current
directory *or of a parent or child directory* (probe P-L5, agy 1.3.3), and it
has no flag for "this directory only". Untether's projects nest, so it never
passes ``--continue``. It reads the one file where agy records the last
conversation run from each directory,
``~/.gemini/antigravity-cli/cache/last_conversations.json``
(``{absolute path: conversation id}``), takes the entry for the exact run
directory and passes ``--conversation=<id>``.

Custom code, recorded in the Antigravity runner's "Native vs custom register"
(the narrow read is decision D33). Retire it when agy scopes ``--continue``
itself.

Rules:

- **Exact path.** The run directory is resolved the way the kernel reports it
  to the agy process Untether starts (``os.path.realpath``: absolute, symlinks
  resolved, no trailing slash) and compared with the keys as plain strings.
  Keys are never normalised and case is never folded, so a parent, child,
  sibling, or a key spelt another way never matches.
- **A shared id is not trusted.** A cross-directory resume makes agy write
  the *other* directory into the file too, so the file means "last
  conversation run from this path", not "started here". When the id for this
  directory is also listed under any other path, the entry is refused.
- **The file is untrusted input.** Missing, not a regular file, unreadable,
  too large, not JSON, not an object of strings, or an id that isn't a
  conversation id: no conversation. Nothing here raises, and nothing falls
  back to ``--continue``.
- **A start or an exit is not a turn.** agy writes the entry as a process
  starts and again as it exits (probed on 1.6.5, headless and terminal; 1.6.4
  also at the end of a turn), so a later turn in an open session doesn't show,
  and an idle one that closes takes the entry over (#1936). Untether knows its
  own turns and puts that right, for a later turn only while nothing has
  written the file since a process of Untether's did: a turn in a terminal
  leaves no trace of its own.
  shortcut: in memory only, blind to the replaced one of an idle exit being run
  again from a terminal, and undone by a write for another folder; read agy's
  own turn times once it offers them.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .antigravity_argv import AgyArgvError, check_conversation

# The real file is ~85 bytes a row (33 rows = 2.8 kB on lba-1, agy 1.3.3).
MAX_CACHE_BYTES = 1024 * 1024

FOUND = "found"
# No entry for this directory: there is nothing to continue yet.
MISSING_REASONS = frozenset({"no_cache", "no_entry"})
SHARED_ID = "shared_id"


# #1936, by real folder: the conversation of Untether's latest finished turn
# there, the one of a follow-up sent since, ``(the one an idle exit left in the
# file, the one it replaced)``, and the file as a process of Untether's left it
# (agy replaces it on every write): one that answered, or one stopped before.
_LAST_TURN: dict[str, str] = {}
_PROMPTED: dict[str, str] = {}
_REPLACED: dict[str, tuple[str, str]] = {}
_SEEN: dict[str, tuple[int, int]] = {}
_STOPPED: dict[str, tuple[int, int]] = {}


def note_prompt(cwd: Path, conversation_id: str) -> None:
    """A follow-up went to an open session: agy records nothing."""
    _PROMPTED[os.path.realpath(cwd)] = conversation_id


def note_end(cwd: Path, conversation_id: str) -> None:
    """Its process is gone. A follow-up it never answered no longer counts, and
    what was used before that isn't known: agy's entry stands until the next
    finished turn."""
    folder = os.path.realpath(cwd)
    if _PROMPTED.get(folder) == conversation_id:
        del _PROMPTED[folder]
        _SEEN.pop(folder, None)
    data, _, stamp = _read_entries()
    if data is not None and stamp and data.get(folder) == conversation_id:
        _STOPPED[folder] = stamp


def note_turn(cwd: Path, conversation_id: str) -> None:
    folder = os.path.realpath(cwd)
    _LAST_TURN[folder] = conversation_id
    _REPLACED.pop(folder, None)
    seen = _SEEN.get(folder)
    note_file(cwd, conversation_id)
    if _PROMPTED.get(folder) == conversation_id or _SEEN.get(folder) != seen:
        _PROMPTED.pop(folder, None)  # answered, or older than this process
    stopped = _STOPPED.pop(folder, None)
    if stopped is not None and stopped == _read_entries()[2]:
        _SEEN[folder] = stopped  # this turn ended after the stop


def note_idle_exit(cwd: Path, conversation_id: str) -> None:
    folder = os.path.realpath(cwd)
    last = _LAST_TURN.get(folder, conversation_id)
    if last != conversation_id:
        _REPLACED[folder] = (conversation_id, last)
    else:
        _REPLACED.pop(folder, None)
    note_file(cwd, conversation_id)


def note_file(cwd: Path, conversation_id: str) -> None:
    """A process of Untether's in this conversation has answered or exited."""
    # Not in a thread: a lookup must never come between the turn and this.
    folder = os.path.realpath(cwd)
    data, _, stamp = _read_entries()
    if data is not None and stamp and data.get(folder) == conversation_id:
        _SEEN[folder] = stamp


@dataclass(frozen=True, slots=True)
class ContinueLookup:
    """``conversation_id`` is set only when ``reason == "found"``. The reason
    is a fixed word for the log; it never carries anything from the file."""

    conversation_id: str | None
    reason: str


def last_conversations_path() -> Path:
    """agy's own record of the last conversation per directory (tests point
    it elsewhere)."""
    return (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "cache"
        / "last_conversations.json"
    )


def _miss(reason: str) -> ContinueLookup:
    return ContinueLookup(conversation_id=None, reason=reason)


def _read(path: Path) -> tuple[bytes | None, str, tuple[int, int] | None]:
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None, "no_cache", None
    except (OSError, ValueError):
        return None, "unreadable", None
    # Checked before opening: a FIFO here would block the read for ever.
    if not stat.S_ISREG(st.st_mode):
        return None, "not_a_file", None
    if st.st_size > MAX_CACHE_BYTES:
        return None, "too_large", None
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())  # the one that is read
            raw = fh.read(MAX_CACHE_BYTES + 1)
    except (OSError, ValueError):
        return None, "unreadable", None
    if len(raw) > MAX_CACHE_BYTES:
        return None, "too_large", None
    return raw, "", (st.st_ino, st.st_mtime_ns)


def _read_entries() -> tuple[dict[str, str] | None, str, tuple[int, int] | None]:
    raw, reason, stamp = _read(last_conversations_path())
    if raw is None:
        return None, reason, None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "not_json", None
    if not isinstance(data, dict) or not all(
        isinstance(value, str) for value in data.values()
    ):
        return None, "wrong_shape", None
    return data, "", stamp


def lookup_conversation(cwd: Path) -> ContinueLookup:
    """The conversation agy last ran from exactly *cwd*, or why there is none
    Untether will resume. Blocking (one small file read); never raises."""
    try:
        target = os.path.realpath(cwd)
    except (OSError, ValueError):
        return _miss("no_run_dir")
    data, reason, stamp = _read_entries()
    if data is None:
        return _miss(reason)
    conversation_id = data.get(target)
    if conversation_id is None:
        return _miss("no_entry")
    left, replaced = _REPLACED.get(target, (None, None))
    if stamp == _SEEN.get(target):
        used = _PROMPTED.get(target) or _LAST_TURN.get(target)
        conversation_id = used or conversation_id
    elif conversation_id == left:
        conversation_id = replaced
    try:
        check_conversation(conversation_id)
    except AgyArgvError:
        return _miss("invalid_id")
    if any(value == conversation_id for key, value in data.items() if key != target):
        return _miss(SHARED_ID)
    return ContinueLookup(conversation_id=conversation_id, reason=FOUND)
