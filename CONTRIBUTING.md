# Contributing to Untether

Thanks for your interest in contributing to Untether! This guide covers everything you need to get started.

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). By participating, you agree to uphold a welcoming, inclusive environment.

## Getting started

### Prerequisites

- **Python 3.12+** — `uv python install 3.14`
- **uv** — `curl -LsSf https://astral.sh/uv/install.sh | sh`
- At least one agent CLI on PATH for integration testing: `claude`, `codex`, `opencode`, `pi` or `agy` (Antigravity CLI). `gemini` and `amp` are still included but deprecated and no longer supported — they're excluded from testing, and when a change breaks their runners, `xfail`/`skip` the test rather than fixing the runner

### Development setup

```sh
git clone https://github.com/littlebearapps/untether.git
cd untether
uv sync --dev                    # install with dev dependencies
uv run pytest                    # verify tests pass
uv run ruff check src tests      # verify lint passes
```

For an editable install (changes take effect immediately):

```sh
pipx install -e .
```

### Running Untether locally

```sh
untether                         # starts with your ~/.untether/untether.toml
untether --debug                 # verbose logging to debug.log
untether doctor                  # validate config and connectivity
```

## Making changes

### Branch naming

Use conventional branch names:

- `feature/<description>` — new features
- `fix/<description>` — bug fixes
- `docs/<description>` — documentation changes
- `refactor/<description>` — code improvements

### Commit messages

Follow [Conventional Commits](https://www.conventionalcommits.org/):

```
feat: add voice note transcription for Pi runner
fix: correct PTY cleanup on session timeout
docs: add OpenCode provider guide
refactor: extract event factory from claude runner
test: add cost tracker budget alert tests
```

### Code style

- **Python 3.12+** features are encouraged (match/case, type unions with `|`, etc.)
- **Ruff** for linting and formatting — run `uv run ruff check src tests` before committing
- **Australian English** in user-facing text (realise, colour, behaviour, licence)
- **Type hints** on all public functions
- **structlog** for logging
- **msgspec** for JSONL parsing
- **anyio** for async code (not raw asyncio)

### Testing

```sh
uv run pytest                           # run all tests
uv run pytest tests/test_claude_control.py -x --no-cov   # run specific test file
uv run pytest -k "test_cost" --no-cov   # run tests matching pattern
uv run pytest --cov                     # run with coverage report
```

**Coverage threshold**: 80% (enforced in `pyproject.toml`). It applies to every run, so pass `--no-cov` when you run only some tests. New features should include tests.

Key test patterns:

- Use **stub subprocess runners** with fake CLI scripts for engine tests
- Use **`FakeTransport`** protocol doubles instead of real Telegram clients
- Verify the **3-event contract**: `StartedEvent` → `ActionEvent(s)` → `CompletedEvent` (live sessions on Claude, Codex app-server and Antigravity may follow it with `TurnEvent` segments, never a second `CompletedEvent`)
- Use **pytest + anyio** for async tests

### Linting

```sh
uv run ruff check src tests             # lint
uv run ruff format src tests            # auto-format (CI also checks formatting)
```

## Architecture overview

```
Telegram ←→ TelegramPresenter ←→ RunnerBridge ←→ Runner (claude/codex/opencode/pi/antigravity/gemini/amp)
                                      |
                                 ProgressTracker
```

- **Runners** (`src/untether/runners/`) — engine-specific subprocess managers
- **RunnerBridge** (`src/untether/runner_bridge.py`) — connects runners to the transport
- **TelegramPresenter** (`src/untether/telegram/bridge.py`) — renders progress and inline keyboards
- **Commands** (`src/untether/telegram/commands/`) — in-chat command handlers

See [Architecture](docs/explanation/architecture.md) for the full breakdown.

## Adding a new engine

1. Create `src/untether/runners/myengine.py` extending `JsonlSubprocessRunner`
2. Create `src/untether/schemas/myengine.py` with msgspec structs
3. Override: `command()`, `build_args()`, `translate()`, `new_state()`
4. Export `BACKEND = EngineBackend(id="myengine", build_runner=..., cli_cmd="myengine")`
5. Register in `pyproject.toml` entry points
6. Add reference docs in `docs/reference/runners/myengine/`
7. Add tests mirroring existing runner test patterns

## Submitting changes

1. Fork the repository
2. Create a feature branch from `dev`
3. Make your changes with tests
4. Verify: `uv run pytest && uv run ruff check src tests && uv run ruff format --check src tests`
5. Push and open a pull request against `dev` — `master` only receives release merges and always matches the latest PyPI release

### Pull request guidelines

- Keep PRs focused — one feature or fix per PR
- Include tests for new functionality
- Update docs if you change user-facing behaviour: add new features to `docs/reference/feature-catalog.md`, and new or changed test files to `docs/reference/test-catalog.md`
- Reference any related issues in the PR description

### Issue tracking

- Every bug fix PR should reference a GitHub issue
- Create issues for bugs you find, even if you fix them immediately
- Use labels: `bug`, `enhancement`, `documentation`
- Link issues in your PR description: `Fixes #N` or `Closes #N`

### Changelog

- Update `CHANGELOG.md` in your PR if it changes user-facing behaviour
- Reference the GitHub issue in the changelog entry: `[#N](https://github.com/littlebearapps/untether/issues/N)`
- Follow the existing format: version heading, dated, categorised sections

## Reporting issues

Use [GitHub Issues](https://github.com/littlebearapps/untether/issues) to report bugs. For feature requests, start in [Discussions → Ideas](https://github.com/littlebearapps/untether/discussions/categories/ideas) — ideas that gather support become tracked issues. Bug reports should include:

- Untether version (`untether --version`)
- Engine and version (e.g., `claude --version`)
- Relevant config (redact your bot token!)
- Steps to reproduce
- Expected vs actual behaviour

## Questions?

- Read the guides in the [help centre](https://littlebearapps.com/help/untether/), or start at [untether.cc](https://untether.cc)
- Ask in [Discussions → Q&A](https://github.com/littlebearapps/untether/discussions/categories/q-a) on GitHub
- Every stable release gets a plain-English post in [Discussions → Announcements](https://github.com/littlebearapps/untether/discussions/categories/announcements)
- Join the [Telegram group](https://t.me/+qBtYAMZLW_JkYWEy)
