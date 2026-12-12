"""The rc install scripts take only the rc wheel from TestPyPI (#1604).

Dependencies must resolve from PyPI alone, so no script may mix the two indexes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SCRIPTS = ["fleet-rollout.sh", "fleet-rollback.sh", "staging.sh"]


@pytest.mark.parametrize("name", SCRIPTS)
def test_no_cross_index_resolution(name: str) -> None:
    text = (SCRIPTS_DIR / name).read_text()
    assert "--extra-index-url" not in text
    assert "unsafe-best-match" not in text


@pytest.mark.parametrize("name", SCRIPTS)
def test_testpypi_only_fetches_the_wheel_without_deps(name: str) -> None:
    # Join backslash continuations so each command is one line.
    commands = (SCRIPTS_DIR / name).read_text().replace("\\\n", " ").splitlines()
    testpypi = [c for c in commands if "test.pypi.org" in c]
    assert testpypi, f"{name} no longer fetches rc wheels from TestPyPI"
    for command in testpypi:
        assert "pip download" in command and "--no-deps" in command, command
