# Step 7 — Fix with verification criteria

Implement the minimal fix. Document a verification spec. Apply
`needs-verification`. Do **not** close the issue.

This file expands the parent command's Step 7 summary. Read both — the parent
file is the orchestration; this file is the canonical checklist.

## Hard release-guard rules (read first)

From `.claude/rules/release-discipline.md` and `.claude/rules/dev-workflow.md`:

- **NEVER push to master.** Hooks block; do not work around. `git push origin
  master` is blocked.
- **NEVER create tags.** `git tag v*` is blocked. `auto-tag-on-master.yml`
  creates tags from stable PR merges.
- **NEVER merge PRs to master from a fix.** Only `/pr-main X.Y.Z --merge` does,
  after Nathan approves the release (the guard asks him to confirm).
- **NEVER run `gh release create`.** Release publishing is automated.
- **NEVER use `--no-verify`, `--no-gpg-sign`, or any hook-skip flag.** Hooks
  block guard-script edits too.
- **NEVER restart `untether.service` (staging) to test code changes.** Restart
  `untether-dev.service` instead. Restarting staging during dev is *always*
  wrong (see `dev-workflow.md`).
- **NEVER edit guard scripts or `.claude/settings.json`.** Only Nathan changes
  them outside Claude Code. The guard blocks Edit/Write on them; never work
  around a block.

The release pipeline is single-gate: `dev` push → TestPyPI; a stable version
PR squash-merged to `master` (by Nathan, or by `/pr-main --merge` on his
explicit go) → auto-tag → release.yml publishes to PyPI. Nathan's approval IS
the release gate.

## The implementation checklist

### 1. Branch off `dev`

```bash
git fetch origin
git checkout dev
git pull --ff-only origin dev
git checkout -b "fix/<issue-N>-<short-slug>"
```

Branch naming: `fix/<N>-<slug>` for bugs, `feature/<slug>` for features.

### 2. Implement the minimal fix

Edit only the files needed. Don't add comments, don't refactor surrounding
code, don't add backwards-compat shims. If the fix is one line, the diff
should be one line.

Follow the area's rule file:
- runner-* changes → `runner-development.md` (3-event contract, session
  locking, signal-death handling, EventFactory).
- telegram-* changes → `telegram-transport.md` (outbox-only writes, 64-byte
  callback, ephemeral cleanup).
- control-channel changes → `control-channel.md` (PTY lifecycle, registry
  cleanup, outline gate, tap claims, plan re-arm).
- No hook injects the area's contract reminders for runner, schema and telegram
  edits; read the area rule yourself.

### 3. Run targeted tests

```bash
uv run pytest tests/test_<area>.py -x -v
```

If this is a new test file, mirror an existing one (e.g.
`test_claude_control.py`, `test_telegram_files.py`). See
`.claude/rules/testing-conventions.md` for stub-subprocess + mock-transport
patterns. Coverage threshold is 80%.

### 4. Run full suite + lint + format

```bash
uv run pytest               # full suite (test count in docs/reference/test-catalog.md)
uv run ruff check src/ tests/      # lint
uv run ruff format src/ tests/   # format — CI checks formatting
```

If lint or format fails, fix and re-run. Never push code that doesn't pass
`ruff format --check`.

### 5. Update CHANGELOG

Find the current release's section in `CHANGELOG.md` — `## vX.Y.Z (unreleased)`
(e.g. `## v0.36.0 (unreleased)`; rc numbers never get their own heading, and
`/pr-main` dates the heading at release). If none exists yet, add one. Add an
entry under the correct subsection (`### breaking`, `### fixes`, `### changes`,
`### docs`, `### tests`):

```markdown
- description of the fix [#N](https://github.com/littlebearapps/untether/issues/N)
```

Every entry MUST include the issue link in the `[#N](https://...)` form.
`scripts/validate_release.py` enforces this in CI.

Note: `validate_release.py` skips rc versions (e.g. `0.36.0rc1`), so CI won't
catch a missing entry mid-line — add it anyway; the stable release collects them.

### 6. Commit + push the feature branch

```bash
git add <path> <path>    # only files you actually changed; never `git add -A`
git commit -m "fix: <one-line description> (#N)"
git push -u origin "fix/<N>-<slug>"
```

Conventional commits: `fix:` for bug fixes, `feat:` for features, `docs:`
for docs, `chore:` for non-functional. Body should be short — the PR
description has the details.

### 7. Open the PR (to `dev`, never to `master`)

```bash
gh pr create --base dev \
  --title "fix: <one-line>" \
  --body "$(cat <<'EOF'
## Summary
- <one to three bullets — what changed and why>

## Issue
Fixes #<N>

## Test plan
- [x] Targeted: uv run pytest tests/test_<area>.py
- [x] Full suite: uv run pytest
- [x] Lint: uv run ruff check src/ tests/
- [x] Format: uv run ruff format --check src/ tests/
- [ ] Integration tests on @untether_dev_bot per release-discipline.md tier

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF
)"
```

The PR targets `dev`. If you accidentally target `master`, `release-guard.sh`
denies a `master` merge whose head isn't `dev` (`release-guard-mcp.sh` covers MCP merges).

### 8. Apply `needs-verification` to the issue

```bash
gh issue edit <N> --add-label "needs-verification"
gh issue comment <N> --body "$(cat <<'EOF'
<paste the Debug Report from output-template.md>
EOF
)"
```

Do **not** close the issue yet: it closes once the fix is merged and live-verified
(`.claude/rules/release-discipline.md`).

## When to use `Co-Authored-By: Claude`

Per global commit conventions: append to commits where Claude wrote the
substantive change. Use the heredoc form:

```bash
git commit -m "$(cat <<'EOF'
fix: <message>

Co-Authored-By: Claude <model> <noreply@anthropic.com>
EOF
)"
```

## Common Untether mistakes to avoid

- **Restarting staging from inside an active session.** The 120s drain
  timeout drops your final response. See `feedback_agent_self_restart_pattern`.
  Use `untether-dev.service` and let hot-reload pick up config changes.
- **Editing `.claude/settings.json` or the guard scripts** (`.claude/hooks/release-guard*.sh`,
  `help-faq-protect.sh`). Forbidden. Don't try.
- **Skipping the test step.** There is no local pre-commit hook, so nothing
  stops a broken commit until CI. Run tests locally first; never `--no-verify`.
- **Committing files with secrets.** No hook in this repo scans for them —
  check staged files before committing, and never bypass a warning from CI
  secret scanning.
- **Adding boilerplate to a tiny fix.** Don't add docstrings, don't refactor,
  don't add comments unless they explain a non-obvious why.
- **Forgetting the FAQ touch-up check.** If the fix changes user-visible
  surfaces (engine support, auth, privacy, approval semantics, cost,
  voice, install paths), update `docs/faq/faq.md` in the same branch. See
  `.claude/rules/help-faq.md`.

## After Step 7

Hand off to Step 8 (`step-verify.md`) for post-fix health check + integration
testing + attestation. Step 7 is "the fix is written and a PR is open"; Step
8 is "the fix is proven safe across the fleet".
