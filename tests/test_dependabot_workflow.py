"""Dependabot auto-merge and CI workflow hardening (#1603)."""

from __future__ import annotations

from pathlib import Path

GITHUB = Path(__file__).resolve().parent.parent / ".github"


def test_auto_merge_gates_on_the_pr_author_and_explicit_patch_or_minor() -> None:
    text = (GITHUB / "workflows" / "dependabot-auto-merge.yml").read_text()
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in text
    assert "github.actor" not in text.replace("not github.actor", "")
    # A "not major" test lets an empty update-type through; only explicit types merge.
    assert "!= 'version-update:semver-major'" not in text
    assert "== 'version-update:semver-patch'" in text
    assert "== 'version-update:semver-minor'" in text


def test_github_actions_updates_have_a_cooldown() -> None:
    text = (GITHUB / "dependabot.yml").read_text()
    actions = text.split('package-ecosystem: "github-actions"')[1].split(
        "package-ecosystem:"
    )[0]
    assert "cooldown:" in actions


def test_ci_never_expands_the_base_ref_inside_run() -> None:
    text = (GITHUB / "workflows" / "ci.yml").read_text()
    assert "BASE_REF: ${{ github.base_ref }}" in text
    assert text.count("${{ github.base_ref }}") == 1
