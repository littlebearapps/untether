---
name: release-coordination
description: >
  Release workflow for Untether — issue audit, version decisions,
  changelog drafting, pre-release validation, tagging, and post-release
  verification. Use when preparing a release or debugging release failures.
triggers:
  - preparing a release or version bump
  - cutting a patch or minor release
  - drafting changelog entries
  - auditing issues before a release
  - debugging a failed release or rollback
  - tagging and publishing to PyPI
---

# Release Coordination

Step-by-step release workflow for Untether. Covers the full lifecycle from issue audit through PyPI publishing and post-release verification.

## Key files

| File | Purpose |
|------|---------|
| `pyproject.toml` | Package version (`version = "X.Y.Z"`) |
| `CHANGELOG.md` | Release notes with issue links |
| `uv.lock` | Locked dependency versions |
| `.github/workflows/release.yml` | PyPI publish for a `v*` tag, dispatched by `auto-tag-on-master.yml` (OIDC trusted publishing; no reviewer gate — the release merge is the approval, see Phase 7) |
| `.github/workflows/ci.yml` | PR/push CI (format, lint, ty, pytest, build, install-test, lockfile, pip-audit, bandit, docs, testpypi-publish, release-validation) |
| `.github/workflows/prerelease-deps.yml` | Weekly pre-release dependency testing (informational) |
| `scripts/validate_release.py` | Automated changelog/version validation (runs in CI on version-bump PRs) |
| `scripts/healthcheck.sh` | Post-deploy health check (systemd, version, logs, Bot API) |
| `scripts/staging.sh` | Staging install helper (TestPyPI rc install, rollback, status). Like `fleet-rollout.sh` and `fleet-rollback.sh`, it downloads only the rc wheel from TestPyPI and takes every dependency from PyPI (#1604) |
| `cliff.toml` | git-cliff config for changelog drafting from conventional commits |
| `.claude/rules/release-discipline.md` | Auto-loaded rule enforcing issue/changelog discipline |

## Release workflow phases

```
1. Issue audit  →  2. Version decision  →  3. Changelog  →  4. Validate  →
5. Integration test  →  5.5. Attestation marker  →  6. rc fleet rollout  →
7. Merge to master (auto tag + PyPI)  →  stable fleet rollout
```

Work happens on `feature/*` / `fix/*` branches → PR → `dev` (rc → TestPyPI) → PR `dev`→`master`. The PyPI release pipeline (`release.yml`) runs on the `v*` tag that `auto-tag-on-master.yml` creates (and dispatches it for) when a stable version is merged to `master` (by Nathan, or by Claude via `/pr-main X.Y.Z --merge` after his explicit approval).

**Phase 5.5 (attestation)** is the gate that makes the fleet rollout safe.
Without it, `scripts/fleet-rollout.sh` refuses to upgrade production hosts.
**Phase 6 (staging + fleet rollout)** parallelises across all 5 hosts —
lba-1 staging, nsd, channelo, sl, mac — instead of staging on lba-1 alone.

## Phase 1: Issue audit

Find commits since the last release that lack GitHub issues.

```bash
# Find the last release tag (from master: release PRs are squash-merged, so on dev
# `git describe` finds an older tag until master is synced back, see Phase 7)
git fetch origin --tags
LAST_TAG=$(git describe --tags --abbrev=0 origin/master)

# List commits since last tag (before that sync it also lists commits already shipped;
# start after dev's `chore(release): X.Y.Z` commit for that release)
git log --oneline "$LAST_TAG"..HEAD

# List open issues
direnv exec . gh issue list --state open

# List recently closed issues
direnv exec . gh issue list --state closed --limit 20
```

**For each commit without a corresponding issue:**

1. Create an issue with: title, description, impact, affected files
2. Label it: `bug`, `enhancement`, or `documentation`
3. If already fixed and live-verified, close with the evidence and the commit/PR in a comment; otherwise add
   `needs-verification` and leave it open (`.claude/rules/release-discipline.md`)

```bash
direnv exec . gh issue create --title "..." --label "bug" --body "..."
direnv exec . gh issue close N --comment "Fixed in <commit-or-PR>. Live check: <evidence>"
```

## Phase 2: Version decision

Analyse commits since the last tag and determine the version bump:

| Bump | When | Examples |
|------|------|---------|
| **Patch** (0.23.x) | Bug fixes only, schema additions for new upstream events, dependency updates | macOS credentials fix, rate_limit_event schema |
| **Minor** (0.x.0) | New features, new commands, new engine support, config additions | `/browse` command, Pi runner, cost tracking |
| **Major** (x.0.0) | Breaking changes to config format, runner protocol, or public API | Remove `untether.bridge`, change TOML schema |

**Decision rule (pre-1.0, `0.x`)**: if ANY entry is `### breaking` or adds features → **minor**. Otherwise → patch. Exception: the already-planned
v0.36.x milestones (v0.36.3, v0.36.4, v0.36.5) keep patch numbers (Nathan, 2026-12-11). A
breaking line never ships as a patch — anyone pinned to `~=0.35` would get it. Example: the 0.35.5rc1–rc20 line carried
six `### breaking` entries, so it shipped as **v0.36.0** and its rcs continued as `0.36.0rcN`
([#947](https://github.com/littlebearapps/untether/issues/947)). If the version changes mid-line, rename the
milestone, the CHANGELOG heading and the rc numbering together.

## Phase 3: Changelog drafting

### Format

```markdown
## vX.Y.Z (YYYY-MM-DD)

### fixes

- description [#N](https://github.com/littlebearapps/untether/issues/N)
  - implementation detail (no issue link needed on sub-bullets)

### changes

- description [#N](https://github.com/littlebearapps/untether/issues/N)

### breaking

- description [#N](https://github.com/littlebearapps/untether/issues/N)

### docs

- description [#N](https://github.com/littlebearapps/untether/issues/N)

### tests

- description [#N](https://github.com/littlebearapps/untether/issues/N)
```

### Rules

- Every entry links to a GitHub issue: `[#N](...)`
- Sub-bullets for implementation details (no issue link needed)
- Sections appear only when they have entries (omit empty sections)
- Put `### breaking` first when present (with a **Migration:** line); the other sections' order isn't enforced
- One changelog section per release — no retroactive edits to prior sections
- Date is the date of the release tag, not the date of the commit

### git-cliff drafting

Use `git-cliff` to generate a draft from conventional commits, then hand-edit:

```bash
git-cliff --unreleased          # draft next release section
git-cliff --latest              # show latest tag's section
```

Config in `cliff.toml` maps `fix:` to fixes, `feat:` to changes, `docs:` to docs, `test:` to tests. Skips `ci:`, `deps:`, `chore:`.

## Phase 4: Pre-release validation

Run all checks before tagging:

```bash
# Tests (all Python versions are tested in CI, but run locally on current)
uv run pytest

# Lint
uv run ruff check src/ tests/

# Format check
uv run ruff format --check src/ tests/

# Lockfile sync
uv lock --check

# Version, changelog and announcement (skips rc versions)
python3 scripts/validate_release.py
```

### Checklist

- [ ] All related GitHub issues exist
- [ ] All issues referenced in CHANGELOG.md with `[#N](...)`
- [ ] `pyproject.toml` version matches changelog heading
- [ ] Tests pass: `uv run pytest`
- [ ] Lint clean: `uv run ruff check src/ tests/`
- [ ] Format clean: `uv run ruff format --check src/ tests/`
- [ ] Lockfile synced: `uv lock --check`
- [ ] Release validation: `python3 scripts/validate_release.py`
- [ ] Stable only: announcement written, `.github/release-announcements/vX.Y.Z.md` (`release.yml` refuses to build without it)
- [ ] FAQ touch-up check: `docs/faq/faq.md` against the new CHANGELOG entries
- [ ] Stable only: master is synced into `dev` (Phase 7)
- [ ] No uncommitted changes: `git status`

## Phase 5: Integration testing (MANDATORY)

**NEVER skip this phase.** Run the structured integration test suite against `@untether_dev_bot` before tagging. See `docs/reference/integration-testing.md` for the full playbook.

**NEVER use `@hetz_lba1_bot` (staging) for initial dev testing. ALWAYS use `@untether_dev_bot` first.** Stage rc versions on `@hetz_lba1_bot` only after dev integration tests pass.

```bash
# Restart dev bot to pick up latest code
systemctl --user restart untether-dev

# Tail logs in a separate terminal
journalctl --user -u untether-dev -f
```

### Required tiers per release type

| Release type | Required tiers | Time |
|---|---|---|
| **Patch** | Tier 7 (command smoke) + Tier 1 (affected engine + Claude) + relevant Tier 6 (stress) | ~30 min |
| **Minor** | Tier 7 + Tier 1 (all 5 supported engines) + Tier 2 (Claude interactive) + relevant Tier 3-4 + Tier 6 + upgrade path | ~75 min |
| **Major** | ALL tiers (1-7), all supported engines, full upgrade path testing | ~120 min |

### What to focus on per change type

| Changed area | Must-run integration tests |
|---|---|
| Runner code (`runners/*.py`) | U1-U4, U6, U7 (all supported engines) |
| Telegram transport (`telegram/*.py`) | T1-T10, S7, S8 |
| Control channel (`claude_control.py`) | C1-C6, T8, S9 |
| Config/settings (`settings.py`) | O1-O9, S5, upgrade path |
| Cost tracking (`cost_tracker.py`) | B1-B3, U8 |
| Progress/formatting (`markdown.py`) | U3, T6, T7, S4, S8 |
| Commands (`commands/*.py`) | Tier 7 (all) + specific command test |

### Automated testing via Telegram MCP

All integration test tiers are fully automated by Claude Code via Telegram MCP tools and Bash. Claude Code sends test prompts to the 5 supported `ut-dev:` engine chats (the deprecated gemini/amp chats are in no tier), reads back responses, verifies expected behaviour, checks logs, and creates GitHub issues for any bugs found.

**MCP tools used:** `send_message`, `get_history`, `get_messages`, `list_inline_buttons`, `press_inline_button`, `reply_to_message`

**Test chat IDs:**

| Chat | Chat ID |
|------|---------|
| `ut-dev: claude` | 5284581592 |
| `ut-dev: codex` | 4929463515 |
| `ut-dev: opencode` | 5200822877 |
| `ut-dev: pi` | 5156256333 |
| `ut-dev · Antigravity` | 5540298446 |
| `ut-dev: gemini` (deprecated) | 5207762142 |
| `ut-dev: amp` (deprecated) | 5230875989 |

**Workflow pattern:**

1. `send_message` — send test prompt or command to engine chat
2. Wait for bot response (sleep 10-30s depending on engine)
3. `get_history`/`get_messages` — read back response, verify content
4. `list_inline_buttons` → `press_inline_button` for interactive tests
5. `reply_to_message` for resume/session continuation tests

**All tiers are fully automatable.** Voice tests use `send_voice`, file/media tests use `send_file`, SIGTERM uses Bash `kill -TERM`, log inspection uses Bash `journalctl`.

**Post-test:** Check dev bot logs via Bash for warnings/errors. Track each test as pass/fail/error with reason. Distinguish Untether bugs from engine API errors. Create GitHub issues for any Untether bugs found.

### Checklist

- [ ] Dev bot restarted: `systemctl --user restart untether-dev`
- [ ] Required tiers executed via `@untether_dev_bot` per release type
- [ ] No warnings/errors in logs: `journalctl --user -u untether-dev --since "1 hour ago" | grep -E "WARNING|ERROR"`
- [ ] Upgrade path tested (minor/major): old config parses, state files survive restart

## Phase 5.5: Integration-test attestation marker

After integration tests pass for a given version, write the attestation marker. This is the precondition for `scripts/fleet-rollout.sh` — without it, fleet rollout to nsd/channelo/sl/mac is gated.

```bash
scripts/run-integration-tests.sh X.Y.ZrcN --manual \
  --tiers "tier7,tier1-claude,tier1-codex" \
  --notes "Tier 7 + Tier 1 all pass on @untether_dev_bot. No log warnings."
```

The marker lands at `~/.untether-dev/integration-test-pass-X.Y.ZrcN.json` with timestamp, tester, tiers, and notes. **One marker per version.** If `0.36.0rc1` → `0.36.0rc2`, write a new marker for rc2.

To invalidate a marker (e.g. discovered a regression post-test):

```bash
rm ~/.untether-dev/integration-test-pass-X.Y.ZrcN.json
# fleet-rollout.sh will now refuse to run for this version
```

`--skip-test-gate` exists on fleet-rollout as an escape hatch. It prints a loud warning and is not recommended for any change that touches production hosts.

## Phase 6: Staging + fleet rollout (parallel across all 5 hosts)

Before tagging a final release, publish a release candidate to TestPyPI and roll it to all 5 hosts in parallel. Both lba-1 staging AND nsd/channelo/sl/mac upgrade together — the integration-test attestation from Phase 5.5 gates the rollout, replacing the previous lba-1-only dogfood window.

### Enter the rc cycle

```bash
# Bump to rc version on the batch's feature/fix branch (entries go under `## vX.Y.Z (unreleased)`; no per-rc heading)
# Edit pyproject.toml: version = "X.Y.Zrc1"
uv lock
git add pyproject.toml uv.lock
git commit -m "chore(release): X.Y.Zrc1"
git push -u origin <branch>  # then PR → dev (/pr-dev); the dev merge publishes to TestPyPI

# Wait for CI to publish to TestPyPI (~3 min), then:
#   1. Run integration tests via @untether_dev_bot (Phase 5)
#   2. Write the attestation marker (Phase 5.5)
#   3. Run fleet rollout (this phase)

scripts/fleet-rollout.sh X.Y.Zrc1                    # all 5 hosts parallel
scripts/fleet-rollout.sh X.Y.Zrc1 --dry-run          # preview
scripts/fleet-rollout.sh X.Y.Zrc1 --only mac         # one host
```

### During the rc cycle

- All 5 bots run the same rc (lba-1, nsd, channelo, sl, mac)
- Each host's `untether-issue-watcher` daemon catches log-pattern bugs auto-tagged with `host:<name>`
- `/monitor untether-fleet` runs cross-host audits in parallel for richer signal
- If bugs found: fix → bump to `X.Y.Zrc2` → push → re-test → re-attest → re-roll
- Rc supersede is supported: `fleet-rollout.sh X.Y.Zrc2` detects in-flight rc1 and replaces

### Promote to release

When the rc cycle is stable, bump to the final version (no rc suffix) and attest it. **Don't roll the fleet yet**: stable versions install from PyPI, which has the version only after Phase 7.

```bash
# Bump pyproject.toml to X.Y.Z, date the `(unreleased)` CHANGELOG heading (/pr-main does both), then:
scripts/run-integration-tests.sh X.Y.Z --manual --notes "Final cut; rc cycle stable"
```

Then proceed to Phase 7. The stable rollout (`scripts/fleet-rollout.sh X.Y.Z`) is its last step, once PyPI has the version and Nathan says so.

### Rollback

```bash
# Single-host rollback
scripts/fleet-rollback.sh X.Y.(Z-1) --only mac
# Whole-fleet rollback to last stable
scripts/fleet-rollback.sh X.Y.(Z-1)
# Legacy single-host helper still works on lba-1 only:
scripts/staging.sh rollback
systemctl --user restart untether
```

### Conventions

- rc versions are **NOT** git-tagged (avoids triggering `release.yml`)
- rc versions get no changelog heading of their own (`validate_release.py` skips them); their entries accumulate under the line's `## vX.Y.Z (unreleased)` heading, dated at the release merge
- Commit message: rc batch PRs squash-merge as `fix: X.Y.ZrcN sweep (#issues…)`; a bare bump is `chore(release): X.Y.ZrcN`
- Attestation marker is **per-version** — `0.36.0rc1` → `0.36.0rc2` each get their own
- Partial fleet failures are reported but NOT auto-rolled-back; operator decides

## Phase 7: Merge to master (single-gate release)

The release flow uses a single approval gate: **Nathan's explicit approval of the release**. Once a PR with a stable version (e.g. `0.35.2`, no rc/a/b/dev suffix) is squash-merged to master, everything else is automatic.

### Before the release PR: sync master into `dev`

A release squash leaves a commit on `master` that `dev` doesn't have, so the next release PR can conflict. If `git fetch origin && git merge-base --is-ancestor origin/master origin/dev` fails, follow `.claude/rules/release-discipline.md` → "Sync master into dev before a release PR": check first that nothing on `master` is missing from `dev` (an "ours" merge silently discards it), then open a PR to `dev` made with `git merge -s ours origin/master`. It must land as a merge commit. Claude only squash-merges, so Nathan lands it from GitHub ("Create a merge commit"). Precedent: [#1561](https://github.com/littlebearapps/untether/pull/1561).

### Claude Code's role

- Prepare the version bump (`pyproject.toml`, `CHANGELOG.md`, `uv.lock`) and open the `dev` → `master` PR (`/pr-main X.Y.Z`)
- Wait for CI to go green, then ask Nathan whether to release
- Only on his explicit go for that version: `/pr-main X.Y.Z --merge` → `gh pr merge <n> --squash --admin`. The guard checks head = `dev` + green CI and asks him to confirm ([#917](https://github.com/littlebearapps/untether/issues/917))
- Verify auto-tag → `release.yml` → PyPI, then run `scripts/fleet-rollout.sh X.Y.Z` when he says so

### Nathan's role

- Review the PR and approve the release (or squash-merge it himself in the GitHub UI)
- Confirm the guard's permission prompt when Claude merges

That's it. No tag creation, no PyPI environment approval. The git tag and PyPI publish happen automatically:

1. **`auto-tag-on-master.yml`** fires on the master push, reads `pyproject.toml`, and pushes a `vX.Y.Z` tag (skips pre-release versions like `0.35.2rc1`)
   and then dispatches `release.yml` itself: the workflow's own tag push doesn't trigger it ([#376](https://github.com/littlebearapps/untether/issues/376))
2. **`release.yml`** runs on that tag (if it never ran, check the dispatch step of the auto-tag run first):
   - Validates the tag matches `pyproject.toml` version
   - Runs the full pytest suite on Python 3.14 only (`ci.yml` covers 3.12–3.14)
   - Builds wheel + sdist via `uv build`, validates with `twine check` and `check-wheel-contents`
   - Publishes to PyPI via OIDC trusted publishing (no manual approval — the PR merge was the approval)
   - Creates a GitHub Release with auto-generated notes and uploads the dist artifacts
   - `announce` job posts `.github/release-announcements/vX.Y.Z.md` (plus a links footer) to **Discussions → Announcements** and links it from the release; idempotent, re-run the job if it fails ([#1008](https://github.com/littlebearapps/untether/issues/1008)). The build job refuses to start without a passing announcement (`scripts/release_announcement.py check`)

### Why the single gate is safe

The defenses that the legacy `pypi` environment reviewer was providing are already covered upstream:

- Branch protection on master: changes only via PR. The release merge needs Nathan's explicit approval — he merges, or Claude via `/pr-main X.Y.Z --merge`, which the guard asks him to confirm (#917)
- `validate_release.py` runs in CI on version-bump PRs (changelog format, issue links, date)
- `release-guard.sh` requires green CI before a `master` merge (`--admin` bypasses the ruleset's own CI requirement)
- `release.yml` re-validates tag-vs-version match, refuses to build a commit that isn't on `master`, and `publish` runs only from a `v*` tag (a manual run on a branch builds but never publishes, [#1580](https://github.com/littlebearapps/untether/issues/1580))
- Repo settings (#1580), required and effective once configured in GitHub (they are not applied yet; check before relying on them): a `pypi` environment deployment policy that allows only `v*` tags (no reviewer rule), and a tag ruleset on `refs/tags/v*` that blocks updates, deletions and force pushes
- PyPI trusted publishing via OIDC (no static API token to leak)
- Claude Code must never create tags or push master — `release-guard.sh` (registered in `.claude/settings.json`, #915) denies both

### Manual override (rare)

If `auto-tag-on-master.yml` fails or you need to tag manually:

```bash
git checkout master && git pull
git tag vX.Y.Z
git push origin vX.Y.Z   # triggers release.yml directly
```

This path is **Nathan-only**: Claude Code must never create `v*` tags (CLAUDE.md release guard; `release-guard.sh` denies `git tag` and tag pushes).

## Post-release verification

```bash
# Check CI release workflow
direnv exec . gh run list --workflow=release.yml --limit=3

# Verify PyPI (wait ~60s for index propagation)
pip index versions untether

# Verify GitHub Release exists
direnv exec . gh release view vX.Y.Z

# Install and test locally
pipx upgrade untether
untether --version

# Health check (after service restart)
scripts/healthcheck.sh --version X.Y.Z
scripts/healthcheck.sh --dev   # no --version: it checks the `untether` on PATH, not the dev venv
```

## Rollback procedures

### Failed CI (tag pushed, PyPI publish failed) — Nathan-only

```bash
# Delete the tag locally and remotely
git tag -d vX.Y.Z
git push origin :refs/tags/vX.Y.Z

```

Then fix the issue through `dev` and a second release PR. That merge makes `auto-tag-on-master.yml` create the tag again and dispatch
`release.yml`, so watch that run and don't re-tag by hand. Use the manual override above only if the auto-tag run fails.

### Bad release (already on PyPI)

1. **Nathan-only:** yank the release in the PyPI web UI (`twine` has no yank command). It is hidden from default installs but still installable by exact version.
2. Cut a patch release with the fix: bump to vX.Y.(Z+1) and follow the full release workflow.

**Never re-upload the same version to PyPI** — PyPI rejects duplicate version numbers even after yanking.

### Revert commit on master — Nathan-only

```bash
git revert <commit-sha>
git push origin master
# Then cut a new patch release
```

## Common failure modes

| Failure | Cause | Fix |
|---------|-------|-----|
| `release.yml` fails at version check | Tag doesn't match `pyproject.toml` version | Nathan-only: delete the tag, fix the version, re-tag (Rollback procedures) |
| `release.yml` fails at pytest | Tests pass locally but fail in CI | Reproduce on Python 3.14, the only version that job uses; check platform differences |
| `uv lock --check` fails | `pyproject.toml` changed without running `uv lock` | Run `uv lock` and commit `uv.lock` |
| Changelog missing issue links | Issue not created before release | Create issue retroactively, amend changelog in next release |
| PyPI publish fails with 403 | Trusted publisher not configured for this repo | Check PyPI project settings → Publishing → Trusted Publishers |
| GitHub Release not created | The `softprops/action-gh-release` step in `release.yml` failed or was skipped | Check the `release.yml` run log for that step |

## Untether-specific considerations

- **macOS vs Linux**: Some features are platform-specific (e.g., Keychain credential storage). Test on both when possible.
- **Engine compatibility**: Version bumps may coincide with upstream CLI changes (Claude Code, Codex). Note upstream version requirements in changelog.
- **Schema forward-compatibility**: Use `forbid_unknown_fields=False` on msgspec structs so new upstream JSONL fields don't break existing releases.
- **Entry points**: New engines require `pyproject.toml` entry point registration — `uv lock` must follow.
