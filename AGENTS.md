# Untether — Agent Instructions

Telegram bridge for AI coding agents. Control Claude Code, Codex, OpenCode, Pi, and Antigravity CLI (v0.36.1+, engine id `antigravity`, never `gemini`) from your phone (Gemini CLI and Amp are deprecated and unsupported — when a sweep breaks them, xfail/skip the test rather than fixing the runner) or any device — agents run on your machine in the background while you're away from the terminal. Features interactive permissions, voice input, cost tracking, and live progress streaming.

Engine parity roadmap: v0.36.1 Antigravity (#558) and v0.36.2 Codex app-server (#1112) shipped; v0.36.3 is the security release; OpenCode ACP (#971–#974) and Antigravity ACP (#1481) follow in v0.36.4.
Codex app-server is not a new engine: it stays the `codex` id, opt-in per install with `transport = "app-server"` under `[engines.codex]` or `[codex]`, never both (exec is the default).
OpenCode support means the 1.x CLI (npm `opencode-ai`); 2.x (`@opencode/cli`) is refused before spawning (#970).
Website: https://untether.cc · Help centre (user docs, synced flat from `docs/` on `master`): `https://littlebearapps.com/help/untether/<file-stem>/`

## Architecture

```
Telegram <-> TelegramPresenter <-> RunnerBridge <-> Runner (claude/codex/opencode/pi/antigravity/gemini/amp)
                                       |
                                  ProgressTracker
```

- **Runners** (`src/untether/runners/`) — engine-specific subprocess managers; Antigravity's approval/question/steer gate (agy plugin) is `src/untether/antigravity/`, its argv checks `src/untether/utils/antigravity_argv.py`; Codex's app-server transport is `codex_app_server.py` (+ `codex_rpc.py`, `codex_approvals.py`, `codex_reads.py`); the engine-neutral approval/question registry is `src/untether/interactive/`
- **RunnerBridge** (`src/untether/runner_bridge.py`) — connects runners to Telegram presenter
- **TelegramPresenter** (`src/untether/telegram/bridge.py`) — renders progress, inline keyboards, answers
- **Commands** (`src/untether/telegram/commands/`) — command/callback handlers
- **Schemas** (`src/untether/schemas/`) — msgspec structs for JSONL parsing

## Key conventions

- Python 3.12+, anyio for async, msgspec for JSONL, structlog for logging
- Ruff for linting (`uv run ruff check src/ tests/`), pytest with 80% coverage threshold
- Australian English in user-facing text (realise, colour, behaviour, licence)
- Conventional commits: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`
- Feature branches: `feature/*`, `fix/*`, `docs/*`

## Engine work is native-first (strict)

Every fix, update, enhancement or new feature for a supported engine (Claude Code, Codex, OpenCode, Pi, Antigravity) and for any engine added later must use what the engine ships natively: CLI flags, config, hooks, and its protocol's events and mid-session requests (the engine's SDK docs describe these). Build custom Untether functionality only when the engine doesn't provide the feature on Untether's surface (headless, no TypeScript-only or experimental APIs, the user's own login, durable enough for the job), and record the gap in the engine's register under `docs/reference/runners/<engine>/`. Check the installed version's docs before designing, never memory. Don't add an engine's SDK package as a dependency without the maintainer's decision. Gemini CLI and Amp get no feature work. Full rule: `.claude/rules/runner-development.md` → "Native-first".

## Runner 3-event contract

Every run MUST emit exactly:
1. `StartedEvent` — once, when session ID is known
2. `ActionEvent(s)` — zero or more
3. `CompletedEvent` — exactly once, always final

Exception (live sessions: Claude #776, Codex app-server #964, Antigravity `[antigravity] live_sessions` #977): after `CompletedEvent` a runner that keeps its process live may emit later turns as `TurnEvent(started) → ActionEvent* → TurnEvent(completed)` segments. Never a second `CompletedEvent`. See `.claude/rules/runner-development.md`.

Use `EventFactory` for event construction. Never construct event dataclasses directly.

Runner instances are shared across chats: bridge code reads the per-run `RunStreamHandle` (filled by `publish_run_stream()`), never `runner.current_stream` / `runner.last_pid`, which are diagnostics only (#510).

## Telegram transport rules

- ALL writes go through `TelegramOutbox` (never call Bot API directly)
- Callback data max 64 bytes, format: `prefix:action:id`
- Call `answerCallbackQuery` promptly to clear button spinners
- Message limit 4096 chars; Untether splits long responses across multiple messages by default

## Testing

```sh
uv run pytest                                           # all tests
uv run pytest tests/test_claude_control.py -x --no-cov  # one file (the coverage gate fails partial runs)
```

- Use stub subprocess runners with fake CLI scripts
- Use `FakeTransport` protocol doubles (not real Telegram clients)
- Verify 3-event contract in all runner tests

## Commands

| Command | Description |
|---------|-------------|
| `/cancel` | Stop the running agent (an idle live session is closed; pending `/at` runs and loops are dropped too) |
| `/agent` | Show or set engine for this chat |
| `/model` | Override the model for an engine |
| `/planmode` | Set Claude Code permission mode (on/plan-auto/auto/off); in an Antigravity chat `on` = Plan first, `off` = Workspace; Codex: `on`/`plan-auto`/`off` on the app-server transport only |
| `/usage` | Claude subscription quota; Codex ChatGPT plan quota; Antigravity quota groups and AI credits; other engines: the last session's tokens |
| `/stats` | Per-engine session statistics (today/week/all-time) |
| `/auth` | Codex device re-authentication |
| `/export` | Export session transcript |
| `/browse` | Browse project files |
| `/config` | Interactive settings menu |
| `/steer` / `/queue` | Claude, Codex on the app-server transport, or Antigravity with Untether's agy plugin: steer a follow-up into the running session, or queue it (bare form sets the chat/topic default) |
| `/verbose` | Toggle verbose progress mode |
| `/restart` | Gracefully restart Untether |

## Branches, releases and test bots (never break these)

- Work on `feature/*` / `fix/*` / `docs/*` branches → PR to `dev` (publishes an rc to TestPyPI). `master` always matches the latest PyPI release.
- Never push to `master`/`main`, create `v*` tags or create GitHub releases — merging the `dev`→`master` PR is the release, and only Nathan approves it.
- Test local changes on the dev bot (`untether-dev.service`, `@untether_dev_bot`), never staging (`untether.service`, which runs a PyPI/TestPyPI wheel). Never restart Untether from inside an active Untether session — config hot-reloads, and the restart drain drops the final message.
- Every bug fix or significant change needs a GitHub issue, linked from `CHANGELOG.md` under the current `## vX.Y.Z (unreleased)` heading.

## Before committing

```sh
uv run ruff format --check src/ tests/
uv run ruff check src/ tests/
uv run pytest
uv lock --check
```
