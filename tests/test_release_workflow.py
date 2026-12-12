"""release.yml publishes to PyPI only from a `v*` tag on master (#1580)."""

from __future__ import annotations

import re
from pathlib import Path

RELEASE_YML = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release.yml"
)


def _job(name: str) -> str:
    text = RELEASE_YML.read_text()
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"job {name!r} not found in release.yml"
    return match.group(1)


def test_publish_runs_only_from_a_v_tag() -> None:
    assert (
        "if: github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v')"
        in _job("publish")
    )


def test_build_refuses_a_commit_not_on_master() -> None:
    build = _job("build")
    assert "fetch-depth: 0" in build
    assert "git merge-base --is-ancestor HEAD origin/master" in build
