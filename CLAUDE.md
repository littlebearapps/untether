# Untether

Telegram bridge for Claude Code, Codex, OpenCode, Pi, Antigravity and other agent CLIs — control coding agents from your phone.
**Repo**: [littlebearapps/untether](https://github.com/littlebearapps/untether) · **Upstream**: [banteg/takopi](https://github.com/banteg/takopi).
Untether adds interactive permission control (Telegram approval buttons, plan mode, AskUserQuestion), live sessions,
cost/usage tracking and many UX fixes. Interactive features are **Claude Code's**, plus Antigravity's gate-based Ask me
approvals, questions, steer and Plan first card, and Codex's approval cards, plan mode, questions and steer on the opt-in
app-server transport (v0.36.2); OpenCode and Pi run non-interactively.

<!-- Context budget: keep this file under ~200 lines / ~15k chars. Feature detail goes in
     docs/reference/feature-catalog.md, test-file detail in docs/reference/test-catalog.md.
     Area-specific rules go in .claude/rules/*.md WITH `paths:` frontmatter (not `applies_to:`). -->

## Where the detail lives (read on demand)

| Need | Read |
|---|---|
| What a feature does / which file owns it | `docs/reference/feature-catalog.md` |
| What each test file covers (+ counts) | `docs/reference/test-catalog.md` |
| Engine protocol, event mapping | `docs/reference/runners/<engine>/{runner,stream-json-cheatsheet,untether-events}.md` (Codex: `exec-json-cheatsheet.md` + `untether-events.md`; its `runner.md` holds the app-server drift/gate notes) |
| Claude permission modes, live sessions, control channel | `docs/reference/runners/claude/runner.md` |
| Antigravity permission modes, agy gate, `/continue`, native-vs-custom register | `docs/reference/runners/antigravity/runner.md` |
| Telegram transport | `docs/reference/transports/telegram.md` |
| Dev/staging instances | `docs/reference/dev-instance.md` |
| Integration-test playbook (tiers, chat IDs) | `docs/reference/integration-testing.md` |
| Workflow commands / loops | `docs/LOOPS.md` |

Area rules in `.claude/rules/` load automatically when you read matching files; skills in `.claude/skills/` load on demand.

## Architecture

```
Telegram <-> TelegramPresenter <-> RunnerBridge <-> Runner (claude/codex/opencode/pi/antigravity/gemini/amp)
                                       |
                                  ProgressTracker
```

- **Runners** (`src/untether/runners/`) — engine subprocess managers; `claude.py` holds Claude's control channel; `codex_app_server.py` (+ `codex_rpc.py`, `codex_approvals.py`, `codex_reads.py`) is Codex's app-server transport; the engine-neutral approval/question registry is `src/untether/interactive/` (#960)
- **RunnerBridge** (`src/untether/runner_bridge.py`) — runner ↔ presenter, preamble, auto-continue, empty-resume recovery
- **TelegramPresenter** (`src/untether/telegram/bridge.py`) — progress, inline keyboards, answers
- **Commands** (`src/untether/telegram/commands/`) — command/callback handlers
- **Schemas** (`src/untether/schemas/`) — msgspec structs for JSONL; **Triggers** (`src/untether/triggers/`) — cron/webhooks
- Config: `untether.toml` (with `watch_config = true` most sections hot-reload — off by default; `bot_token`, `chat_id`, `session_mode`, `topics`, `message_overflow` need a restart, as do turning `[triggers] enabled` on and a few others: `docs/reference/config.md` → "Hot-reload vs restart-required")

## Engine work is native-first (CRITICAL)

Every fix, update, enhancement or new feature for a supported engine (Claude Code, Codex, OpenCode, Pi, Antigravity)
and for any engine added later **must use what the engine ships natively** — CLI flags, config, hooks, and its
protocol's events and mid-session requests (the engine's SDK docs describe these). Build custom Untether functionality
**only** when the engine doesn't provide the feature *on Untether's surface* (headless, no TypeScript-only or
experimental APIs, the user's own login, durable enough for the job), and record the gap in the engine's register.
Check the installed version's docs before designing, never memory. Taking an engine's SDK package as a dependency is
Nathan's call. Full rule: `.claude/rules/runner-development.md` → "Native-first".

## Deprecated engines (Gemini CLI, AMP)

Both still ship and load but are strictly deprecated and no longer supported — no removal is scheduled, though a future
release may drop them (Gemini: upstream EOL for individual accounts, hangs under Untether until the watchdog cancels;
AMP: remote `426` refusal). **When a cross-engine sweep breaks either runner, `xfail`/`skip` the test — do NOT fix the
runner.** Security and doc-accuracy fixes still apply. Both are excluded from every integration-test tier.

## Other engine notes

- **Antigravity CLI** (`antigravity`, #558) is its own engine from v0.36.1 and must never reuse the `gemini` id. The
  permission mode is chosen before the run: Workspace (default; no-shell agent), Plan first (agy plan mode + Approve
  Plan card), Full access (bypass), or Ask me (bypass only once Untether's agy-gate plugin is ready; the gate also
  carries question buttons and steer). One `agy` process per message unless `[antigravity] live_sessions = true`
  (#977, off by default: Workspace and Full access chat runs keep a warm process). Every value that reaches `agy`'s argv goes through
  `utils/antigravity_argv.py` (`--flag=value` only). Detail: the `antigravity-cli` skill.
- **Codex app-server** (v0.36.2, #1112) is not a new engine: it stays the `codex` id, chosen per install by
  `transport = "exec" | "app-server"` under `[engines.codex]` or `[codex]`, never both: the flat table is then ignored
  (#962). Exec is the default; app-server adds approval cards and tiers, plan mode, questions,
  steer, live sessions, native `/compact`, context % and cancel via `turn/interrupt`, and runs read-only in projects
  Codex doesn't trust. App-server counts as native despite the CLI's Experimental label; use `experimentalApi`
  fields only for plan mode (#965). See the exception in `.claude/rules/runner-development.md`.
- Engine parity roadmap: v0.36.1 Antigravity (#558) and v0.36.2 Codex app-server (#1112) shipped; v0.36.3 is the
  security release; OpenCode ACP (#971–#974) and Antigravity ACP (#1481) follow in v0.36.4.
- OpenCode support means the 1.x CLI (npm `opencode-ai`); 2.x (`@opencode/cli`) is refused before spawning (#970).

## Commands

```bash
uv run pytest                                  # all tests (80% coverage gate)
uv run pytest tests/test_claude_control.py -x --no-cov  # one file (the coverage gate fails partial runs)
uv run ruff format src/ tests/ && uv run ruff check src/ tests/   # CI checks formatting too
uv lock --check                                # lockfile in sync
python3 scripts/validate_release.py            # changelog/version validation
systemctl --user restart untether-dev          # pick up local source changes (dev bot)
journalctl --user -u untether-dev -f
```

CI (`.github/workflows/`): format, ruff, ty (informational), pytest on 3.12–3.14, build, lockfile, install-test,
pip-audit, bandit, CodeQL, docs; TestPyPI publish on `dev` push; `auto-tag-on-master.yml` + `release.yml` publish stable
versions to PyPI. Third-party actions are pinned to SHAs.

## Dev vs staging (CRITICAL)

| | Staging (`@hetz_lba1_bot`) | Dev (`@untether_dev_bot`) |
|---|---|---|
| Service | `untether.service` | `untether-dev.service` |
| Binary | `~/.local/bin/untether` (pipx wheel) | `.venv/bin/untether` (editable) |
| Config | `~/.untether/untether.toml` | `~/.untether-dev/untether.toml` |

- **NEVER restart `untether.service` (staging) to test local code** — it runs a PyPI/TestPyPI wheel. Restart it only after
  `scripts/staging.sh install X.Y.ZrcN` or `pipx upgrade untether`.
- **ALWAYS test via `untether-dev` / `@untether_dev_bot`.** Never test against staging.
- Never `systemctl restart` the Untether service that hosts your session — config hot-reloads, and the restart drain drops
  the final message.

## Release guard (CRITICAL)

- Branches: `feature/*` / `fix/*` → PR → `dev` (→ TestPyPI) → PR → `master` (→ PyPI). Master always matches latest PyPI.
- Everyday work goes to `dev` → TestPyPI only. Allowed: push feature branches, `gh pr create --base dev`,
  `gh pr merge <n> --squash` when base = `dev`.
- **CodeRabbit before every merge to `dev`:** one review of the whole PR, once all its fixes are in, not one per fix. Investigate every
  finding and fix the real ones before merging; replies are optional. Steps: `.claude/rules/release-discipline.md` → "CodeRabbit before a merge to dev".
- Merging the `dev`→`master` PR is the release (auto-tag → `release.yml` → PyPI → fleet rollout). Claude may do it
  **only** after Nathan explicitly approves that version in the conversation, via `/pr-main X.Y.Z --merge`
  (`gh pr merge <n> --squash --admin`). The guard then requires head = `dev` + green CI and **asks Nathan to confirm**
  ([#917](https://github.com/littlebearapps/untether/issues/917)). Never infer approval; never retry a declined prompt.
- Claude Code **MUST NOT** push to `master`/`main`, create `v*` tags or run `gh release create` — the pipeline does.
- GitHub rulesets + CODEOWNERS (`* @littlebearapps/core`) block direct pushes to `master`, but Nathan's admin token
  bypasses review and CI with `--admin`, so the local guard ([#915](https://github.com/littlebearapps/untether/issues/915),
  registered in `.claude/settings.json`) is what gates a Claude release merge. It denies master/main pushes, tags,
  releases and non-`dev`-head or red-CI `master` merges, and asks before a release merge, any `gh workflow run` / `gh run rerun`, or a non-dev Untether restart.
  Its sibling-path checks ([#1242](https://github.com/littlebearapps/untether/issues/1242)) also deny retargeting a PR to `master`
  (`gh pr edit --base`, `gh api …/pulls/<n>` with `base=`), risky `gh` aliases and curl/wget writes to the GitHub API,
  and ask before `gh repo set-default` or showing the `gh` token. Every `git push` must name its branch
  (`git push -u origin <branch>`): a bare push, `HEAD`, `@` or a variable target is denied ([#1390](https://github.com/littlebearapps/untether/issues/1390)).
  It's a tripwire, not a boundary — obey the rules regardless, and never work around a block. **Never edit
  `.claude/settings.json` or the guard scripts** (`.claude/hooks/release-guard*.sh`, `help-faq-protect.sh`); personal
  settings go in `.claude/settings.local.json`.
- `docs/faq/faq.md` backs the marketing-site FAQPage schema: **never delete or move it**; editing is encouraged.

## Release workflow (summary — full rules in `.claude/rules/release-discipline.md`)

1. **Dev** — fix, unit tests, test via `@untether_dev_bot`, integration tests per `docs/reference/integration-testing.md`.
2. **rc** — bump `X.Y.ZrcN`, merge to `dev` (TestPyPI), attest with `scripts/run-integration-tests.sh X.Y.ZrcN --manual`,
   then `scripts/fleet-rollout.sh X.Y.ZrcN` (5 hosts: lba-1 staging, nsd, channelo, sl, mac). The marker is the gate.
3. **Stable** — `/pr-main X.Y.Z` (bump, CHANGELOG, PR `dev`→`master`); on Nathan's explicit go, `/pr-main X.Y.Z --merge`
   (or Nathan merges), then `scripts/fleet-rollout.sh X.Y.Z` once PyPI has it.

Pre-1.0, a line with new features, a new engine or any `### breaking` entry ships as a **minor**; a fixes-only line is a
patch (Nathan, 2026-12-11; precedent: the 0.35.5rc1–rc20 line shipped as **v0.36.0**, [#947](https://github.com/littlebearapps/untether/issues/947)).
The v0.36.x line keeps patch numbers for milestones already planned (v0.36.3, v0.36.4, v0.36.5); the rule applies from v0.37.0.

**NEVER skip integration testing or the attestation gate.** Every bug fix / significant change needs a GitHub issue
(labels `bug`/`enhancement`/`documentation`, `severity:*`, `priority: *`), linked from CHANGELOG as
`[#N](https://github.com/littlebearapps/untether/issues/N)`. Auto-filed issues carry `auto:error-report` (issue-watcher
daemon) or `auto:monitor-audit` (`/monitor`).

**Milestone titles and descriptions are public:** littlebearapps.com shows open milestones as the Untether roadmap. Keep
each description to one or two user-facing sentences (Australian English). No file paths, renaming history, status logs,
issue chains or open security gaps — working notes go in the tracking issue or a gitignored `docs/plans/` file
([#1018](https://github.com/littlebearapps/untether/issues/1018)).

## Conventions

- Python 3.12+, anyio (async), msgspec (JSONL), structlog (logging), ruff, pytest + coverage
- Runner backends registered via entry points in `pyproject.toml`
- Australian English in user-facing text; conventional commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`)
- **Whoever makes a git worktree removes it once it's no longer needed**, their agents' ones too. Check at the end of
  each round, green or not. From the main checkout: `python3 scripts/remove_worktree.py <path>`. It keeps the branch and
  refuses if anything would be lost.
  Never run `git worktree remove` by hand: it silently deletes gitignored files, such as notes in `docs/plans/`.
- Every new feature bullet → `docs/reference/feature-catalog.md`; every new/changed test file → `docs/reference/test-catalog.md`
