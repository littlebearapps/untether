"""#1595: state files Untether writes are private to the service user."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from untether.utils.json_state import atomic_write_json


@pytest.fixture
def loose_umask():
    old = os.umask(0o002)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_new_state_file_is_0600_and_dir_0700(tmp_path: Path, loose_umask) -> None:
    path = tmp_path / "state" / "pending_finals.json"
    atomic_write_json(path, {"answer": "private"})
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700


def test_rewrite_tightens_existing_file(tmp_path: Path, loose_umask) -> None:
    path = tmp_path / "active_loops.json"
    path.write_text("{}")
    path.chmod(0o664)
    atomic_write_json(path, {"prompt": "x"})
    assert _mode(path) == 0o600


def test_explicit_mode_still_honoured(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    atomic_write_json(path, {}, mode=0o640)
    assert _mode(path) == 0o640
