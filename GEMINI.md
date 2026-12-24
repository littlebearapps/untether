# Untether — Gemini Instructions

Telegram bridge for AI coding agents. Control Claude Code, Codex, OpenCode, Pi and Antigravity CLI (engine id `antigravity`, never `gemini`) from your phone (Gemini CLI and Amp are deprecated) or any device — agents run on your machine in the background while you're away from the terminal. Features interactive permissions, voice input, cost tracking, and live progress streaming.

Website: https://untether.cc · Help centre (user docs, synced flat from `docs/` on `master`): `https://littlebearapps.com/help/untether/<file-stem>/`

## Stack & conventions

- Python 3.12+, anyio for async, msgspec for JSONL parsing, structlog for logging
- Ruff for linting/formatting, pytest + anyio for testing (80% coverage threshold)
- Australian English in user-facing text (realise, colour, behaviour, licence)
- Conventional commits: feat:, fix:, docs:, refactor:, test:, chore:

## Architecture

```
Telegram <-> TelegramPresenter <-> RunnerBridge <-> Runner (claude/codex/opencode/pi/antigravity/gemini/amp)
                                       |
                                  ProgressTracker
```

- Runners (src/untether/runners/) — engine subprocess managers
- RunnerBridge (src/untether/runner_bridge.py) — connects runners to transport
- TelegramPresenter (src/untether/telegram/bridge.py) — message rendering
- Commands (src/untether/telegram/commands/) — Telegram command handlers
- Schemas (src/untether/schemas/) — msgspec structs for JSONL decoding

## Key rules

- Runner 3-event contract: StartedEvent -> ActionEvent(s) -> CompletedEvent (always); live sessions (Claude #776, Codex app-server #964, Antigravity #977) may follow it with TurnEvent(started) -> ActionEvent(s) -> TurnEvent(completed) segments, never a second CompletedEvent
- Runner instances are shared across chats: bridge code reads the per-run RunStreamHandle, never runner.current_stream / runner.last_pid (#510)
- Use EventFactory for event construction, never construct dataclasses directly
- ALL Telegram writes go through TelegramOutbox (never call Bot API directly)
- Callback data max 64 bytes (Telegram-enforced)
- Use anyio (not raw asyncio), msgspec.Struct (not dataclasses for schemas)

## Testing

- Stub subprocess runners with fake CLI scripts
- FakeTransport protocol doubles (not real Telegram clients)
- Verify 3-event contract in runner tests
- Run: uv run pytest, uv run ruff format --check src/ tests/, uv run ruff check src/ tests/

## Key files

- runners/claude.py — Claude Code runner with interactive features
- runners/codex.py, runners/codex_app_server.py — Codex runner; `codex exec` by default, opt-in `transport = "app-server"` under `[engines.codex]` or `[codex]` (never both) adds approvals, plan mode, steer and live sessions
- runners/antigravity.py — Antigravity CLI (`agy`) runner; argv values only via utils/antigravity_argv.py (`--flag=value`), agy text only via utils/antigravity_redact.py
- antigravity/ — Untether's agy plugin gate (Ask me approvals, questions, steer)
- runners/gemini.py — Gemini CLI runner (deprecated, unsupported — xfail/skip on sweeps, don't fix)
- runners/amp.py — AMP CLI runner (deprecated, unsupported — xfail/skip on sweeps, don't fix)
- runner_bridge.py — Runner-to-transport bridge
- cost_tracker.py — Per-run/daily cost tracking
- telegram/bridge.py — Telegram message rendering
- telegram/commands/claude_control.py — Approve/Deny/Discuss callback handler
- markdown.py — Progress/final message formatting
