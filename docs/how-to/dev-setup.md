# Dev setup

Set up Untether for local development, run checks, and test changes safely via the dev instance before releasing to production.

## Clone and install

```bash
git clone https://github.com/littlebearapps/untether
cd untether

# Run directly with uv (installs deps automatically)
uv run untether --help
```

## Install as a local tool (optional)

```bash
uv tool install .
untether --help
```

## Two-instance model

!!! note "systemd is optional"
    The two-instance systemd model below is a Linux power-user setup. On any platform (including Linux), you can just run `untether` in a terminal — Ctrl+C and re-run to pick up changes.

Untether runs two separate instances on the same machine:

| | Production | Dev |
|---|---|---|
| **Service** | `untether.service` | `untether-dev.service` |
| **Bot** | `@your_production_bot` | `@your_dev_bot` |
| **Source** | PyPI wheel (frozen) | Local editable (`src/`) |
| **Config** | `~/.untether/untether.toml` | `~/.untether-dev/untether.toml` |
| **Binary** | `~/.local/bin/untether` (pipx) | `.venv/bin/untether` (editable) |

!!! warning "Never restart production to test local changes"
    `systemctl --user restart untether` does NOT pick up local code changes — production runs a frozen PyPI wheel. Restarting production during development is always wrong and risks disrupting live chat.

## Development cycle

The standard workflow:

```bash
# 1. Edit source code
vim src/untether/telegram/commands/my_feature.py

# 2. Run checks
uv run pytest && uv run ruff check src/ tests/

# 3. Restart to pick up changes
uv run untether                      # Ctrl+C first if already running
# Or on Linux with systemd:
# systemctl --user restart untether-dev
# journalctl --user -u untether-dev -f

# 4. Test via @your_dev_bot in Telegram
```

```
$ journalctl --user -u untether-dev -f
Mar 10 09:15:23 <host> untether[12345]: untether.started version=0.36.1 engine=codex projects=3
Mar 10 09:15:23 <host> untether[12345]: telegram.connected bot=@your_dev_bot
Mar 10 09:15:23 <host> untether[12345]: telegram.polling started
```

<!-- TODO: capture screenshot -->
<!-- <img src="../assets/screenshots/journalctl-startup.jpg" alt="journalctl output showing untether-dev starting cleanly" width="360" loading="lazy" /> -->

Always test via the dev bot before merging. Never send test messages to the production bot.

## Run checks

```bash
# Individual checks
uv run pytest                        # tests (Python 3.12+, 80% coverage threshold)
uv run ruff check src tests          # linting
uv run ruff format --check src tests # formatting
uv run ty check src tests            # type checking (informational in CI)

# All at once
just check
```

!!! tip "Format before committing"
    Always run `uv run ruff format src/ tests/` before committing — CI checks formatting strictly.

## CI pipeline

GitHub Actions runs these checks on every push and PR:

| Job | What it checks |
|-----|---------------|
| format | `ruff format --check --diff` |
| ruff | `ruff check` with GitHub annotations |
| ty | Type checking (informational, not blocking) |
| pytest | Tests on Python 3.12, 3.13, 3.14 with 80% coverage |
| build | `uv build` wheel + sdist validation |
| lockfile | `uv lock --check` ensures lockfile is in sync |
| install-test | Clean wheel install + import smoke-test (catches undeclared deps) |
| pip-audit | Dependency vulnerability scanning |
| bandit | Python security static analysis |
| docs | Documentation site build (zensical) |
| testpypi-publish | Publishes the rc wheel to TestPyPI on pushes to `dev` |
| release-validation | `scripts/validate_release.py` changelog/version checks on PRs that bump the version |

CodeQL runs in its own workflow (`codeql.yml`).

## Test conventions

- **Framework:** pytest + anyio for async tests
- **Coverage:** 80% threshold enforced in `pyproject.toml`
- **Patterns:** Stub subprocess runners with fake CLI scripts, mock transport with `FakeTransport` dataclass
- **Key test files:** `test_claude_control.py`, `test_callback_dispatch.py`, `test_cost_tracker.py` (current counts per file are in the [test catalogue](../reference/test-catalog.md))

Run specific test files. Pass `--no-cov`, or the 80% coverage threshold fails a partial run even when every test passes:

```bash
uv run pytest tests/test_claude_control.py -x --no-cov    # stop on first failure
uv run pytest tests/test_export_command.py -v --no-cov    # verbose output
uv run pytest -k "test_approve" --no-cov                  # run tests matching pattern
```

## Promoting to production

Only after code is merged and released to PyPI:

```bash
# Upgrade the package
uv tool upgrade untether       # or: pipx upgrade untether

# Restart to apply:
/restart                           # from Telegram (preferred — drains active runs)
# Or from terminal: Ctrl+C first if running, then: untether
# Or on Linux with systemd: systemctl --user restart untether
```

!!! note "Graceful restart"
    Sending `/restart` in Telegram lets active runs finish before the service exits. This avoids interrupting in-progress tasks.

## Branch naming

Follow conventional branch names:

- `feature/*` — new features
- `fix/*` — bug fixes
- `docs/*` — documentation changes

## Related

- [Troubleshooting](troubleshooting.md) — common issues and debug mode
- [Operations and monitoring](operations.md) — `/ping`, `/restart`, hot-reload
- [Contributing guide](https://github.com/littlebearapps/untether/blob/master/CONTRIBUTING.md) — full contribution guidelines
