---
name: codex-opencode-pi
description: >
  Codex CLI, OpenCode CLI, and Pi CLI runner protocols for Untether.
  Covers JSONL event types, event translation, resume mechanisms,
  and key differences between engines. OpenCode and Pi are non-interactive;
  Codex is too on the default exec transport, while its opt-in app-server
  transport adds approvals, plan mode and steer (detail in the Codex runner.md).
triggers:
  - working on Codex runner code
  - working on OpenCode runner code
  - working on Pi runner code
  - adding support for a new engine
  - comparing engine event models
  - debugging non-Claude runner streams
---

# Codex, OpenCode, and Pi Runner Protocols

Antigravity CLI (`agy`) has its own skill, `antigravity-cli` (pre-run permission modes + the agy gate).

OpenCode, Pi and Codex on the default `exec` transport are **non-interactive** — no control channel, no permission prompts. They extend `JsonlSubprocessRunner` and use its `run_impl` (OpenCodeRunner and CodexRunner only wrap it with a pre-spawn check: OpenCode 2.x, #970; a prompting Codex tier on exec, #421). Codex's opt-in `app-server` transport (`CodexAppServerRunner`, #962) replaces `run_impl` with a JSON-RPC session that adds approval cards, plan mode, steer and live sessions; it is documented in `docs/reference/runners/codex/runner.md`, not here.

A failed **resumed** run keeps the chat's saved session unless the error names the resume itself (`_RESUME_FAILURE_RE` in `runner_bridge.py`: Codex `no rollout found`, OpenCode `Session not found`, Pi `No session found`, …) — none of the three reports `num_turns`, so the Claude-style 0-turn rule can't apply (#952). A new "session not found" wording must be added there.

## Quick comparison

| Aspect | Codex | OpenCode | Pi |
|--------|-------|----------|-----|
| **CLI** | `codex exec --json` | `opencode run --format json` | `pi --print --mode json` |
| **Event model** | Turn-based (items in turns) | Step-based (tools in steps) | Agent-based (messages + tools) |
| **Resume line** | `` `codex resume <thread_id>` `` | `` `opencode --session ses_XXX` `` | `` `pi --session <token>` `` |
| **Resume token** | thread_id (UUID) | `ses_` + alphanumerics | full session UUID (#1264) or path |
| **Final answer** | `agent_message` item | Accumulated `text` events | `message_end` assistant content |
| **Error signal** | `turn.failed` | `error` event / missing `step_finish` | `stopReason` in `message_end` |

---

## Codex

### Key files

| File | Purpose |
|------|---------|
| `src/untether/runners/codex.py` | `CodexRunner` implementation |
| `src/untether/schemas/codex.py` | msgspec structs for Codex events |
| `docs/reference/runners/codex/exec-json-cheatsheet.md` | JSONL event shapes |
| `docs/reference/runners/codex/untether-events.md` | Event mapping spec |
| `docs/reference/runners/codex/runner.md` | Transports (exec vs app-server), approvals and tiers, plan mode, live sessions, drift probe + support gate, native-vs-custom register |
| `src/untether/runners/codex_app_server.py`, `src/untether/schemas/codex_app_server.py` | App-server runner (#962), support gate (#961) and the protocol contract it checks |
| `src/untether/runners/codex_rpc.py`, `codex_approvals.py`, `codex_reads.py` | JSON-RPC peer, approval cards (#963), zero-token reads (quota, models, config) |

### CLI invocation (exec transport)

```bash
codex [extra_args…] [--profile P] [--model=MODEL] [-c model_reasoning_effort=LEVEL] \
  [-c web_search="live"|"disabled"] exec --json --skip-git-repo-check --color=never \
  [--sandbox read-only -c approval_policy="never"] [--cd=<folder> resume <thread_id> | --cd=<folder> resume --last] -
```

- Prompt on stdin (trailing `-` means read stdin)
- Resume: `--cd=<run folder> resume <thread_id> -` (`resume --last -` for `/continue`); without `--cd` Codex works in the folder saved with the thread (#1866)
- Safe mode is genuinely read-only: `--sandbox read-only -c approval_policy="never"` (exec-level, so they outrank root-level flags; without the policy Codex's own reviewer could grant a write), only in `safe` permission mode, or for a resume in a folder Codex doesn't trust (#1866), and before `resume` (`codex exec resume` has no `--sandbox`); no `--ask-for-approval` — `codex exec` forces approval `never` itself (#830)
- `extra_args` sit at the root (before `exec`) and are checked by `runners/extra_args_guard.py`: bypass/sandbox-escape flags (`--yolo`, `--sandbox danger-full-access`, `-c …danger…`, `-C/--cd`, …) disable the engine at load (#209); the `-c` substring check runs over the raw `key=value` plus its TOML-decoded key and value, so `\uXXXX` escapes and quoted keys can't hide a word (#1602, `_config_override_text`); `--trust` (0.169.0) is refused too, since it saves project trust for future chats (#1040); `--cloud` / `--env` (0.174.0) are refused because they move the session to Codex Cloud, outside Untether's permission modes (#1514)
- `--skip-git-repo-check --color=never` for clean output

### JSONL events

| Event | Untether mapping |
|-------|-----------------|
| `thread.started` | `StartedEvent(resume=thread_id)` |
| `item.started` | `ActionEvent(phase="started")` |
| `item.updated` | `ActionEvent(phase="updated")` |
| `item.completed` | `ActionEvent(phase="completed")` |
| `turn.completed` | `CompletedEvent(ok=True, answer=final_answer)` |
| `turn.failed` | `CompletedEvent(ok=False, error=message)` |
| `turn.*` after the first turn (active goal, #1746) | `TurnEvent(started / completed)` segments, read until Codex exits |
| `error` (transient) | Progress note (reconnect handling) |

### Item types

| Item type | ActionKind | Notes |
|-----------|-----------|-------|
| `command_execution` | `command` | ok = (status=="completed" && exit_code==0) |
| `mcp_tool_call` | `tool` | Title: `server.tool` |
| `file_change` | `file_change` | `detail.changes = [{path, kind}]` |
| `web_search` | `web_search` | Title: query / url / pattern from the untyped `action`; placeholder `web search` on started (#419) |
| `todo_list` | `note` | `detail.done`, `detail.total` |
| `reasoning` | `note` | Reasoning text |
| `agent_message` | (not emitted) | Stored as final answer candidate |
| `error` (item) | `warning` | Non-fatal warning: `ok=True`, title prefixed `⚠️` (one ⚠️ row, not ✗); Codex emits each config warning twice, so a repeated message is dropped per run (#987) |

### Final answer selection

Multiple `agent_message` items may appear. Selection:
1. Prefer item with `phase == "final_answer"`
2. Fall back to last unnamed `agent_message`
3. Used in `CompletedEvent.answer`

### Config keys

```toml
[codex]
transport = "exec"        # or "app-server" (#962); exec is the default
profile = "Codex"         # Codex profile name (exec only; refused on app-server)
# additional CLI flags (app-server accepts only -c/--enable/--disable/--strict-config). Unset means this value;
# setting your own list replaces it, so keep `notify=[]` or Codex's notify hook runs again
extra_args = ["-c", "notify=[]"]
```

---

## OpenCode

### Key files

| File | Purpose |
|------|---------|
| `src/untether/runners/opencode.py` | `OpenCodeRunner` implementation |
| `src/untether/schemas/opencode.py` | msgspec structs for OpenCode events |
| `docs/reference/runners/opencode/runner.md` | Runner spec |
| `docs/reference/runners/opencode/stream-json-cheatsheet.md` | JSONL event shapes |
| `docs/reference/runners/opencode/untether-events.md` | Event mapping spec |

### CLI invocation

```bash
opencode run --format json [--session=SESSION_ID | --continue] [--model=MODEL] [--variant=LEVEL] < <prompt>
```

- Prompt on stdin, never in argv (#1781); flag values use the joined `--flag=value` form (#1034: yargs reads a
  dash-leading separate token as another flag)
- Resume: `--session=ses_XXX`
- `/reasoning` → `--variant` (names depend on the provider; common ones are suggested, any other passes through;
  not `--thinking`, which only shows thinking blocks) (#1519)
- Session IDs: `ses_` prefix + alphanumerics; `/continue` passes `--continue`
- **Supported CLI: OpenCode 1.x (npm `opencode-ai`) only** (#970). `run_impl` probes `opencode --version` off the
  event loop (cached per binary path + mtime; failed probes aren't cached) and refuses 2.x (`@opencode/cli`, which runs
  prompts on a shared background service outside Untether's process control) with one `completed_error` carrying
  `PRESPAWN_BLOCKED_KEY`, so nothing spawns and the saved session is kept. An unparsable version fails open
  (`opencode.version.unknown`). Tests stub the probe via an autouse fixture in `tests/conftest.py`
- `run` auto-**rejects** `ask` permissions (never auto-approves; only `--dangerously-skip-permissions`, which Untether
  doesn't pass) and denies `question`/`plan_enter`/`plan_exit`. A run that ends on such a rejection ends as an error naming the permission, not "done" (#1384). OpenCode does auto-compact, but `run --format json`
  doesn't report it (#969)

### JSONL events

| Event | Untether mapping |
|-------|-----------------|
| `step_start` (first, with `sessionID`) | `StartedEvent(resume=sessionID)` |
| `tool_use` (status="completed") | `ActionEvent(phase="completed", ok=exit==0)` |
| `tool_use` (status="error") | `ActionEvent(phase="completed", ok=False)` |
| `text` | Final-answer part (no action): each event is one complete part, keyed by `part.id` and joined with a blank line (#955) |
| `step_finish` (reason="stop") | `CompletedEvent(ok=True, answer=text)` |
| `error` | `CompletedEvent(ok=False, error=message)` |

### Tool mapping

| Tool | ActionKind |
|------|-----------|
| `bash`, `shell` | `command` |
| `edit`, `write`, `multiedit` | `file_change` |
| `apply_patch` (GPT models) | `file_change`, files from OpenCode's own list (#1520) |
| `read`, `glob`, `grep` | `tool` |
| `websearch`, `web_search`, `webfetch`, `web_fetch` | `web_search` |
| `todowrite`, `todoread` | `note` |
| `task` | `tool` |
| (other) | `tool` |

### Usage

Each `step_finish`'s cost and tokens accumulate into `OpenCodeStreamState`; `_build_usage()` puts them on
`CompletedEvent.usage` (`total_cost_usd` + `usage{input,output,reasoning,cache_*}_tokens`). The bridge accumulates
them per session for `/usage` and `/export` (#417).

### Config keys

```toml
[opencode]
model = "anthropic/claude-sonnet-5-5"   # must be OpenCode's provider/model form; bare names fail
```

---

## Pi

### Key files

| File | Purpose |
|------|---------|
| `src/untether/runners/pi.py` | `PiRunner` implementation |
| `src/untether/schemas/pi.py` | msgspec structs for Pi events |
| `docs/reference/runners/pi/runner.md` | Runner spec |
| `docs/reference/runners/pi/stream-json-cheatsheet.md` | JSONL event shapes |
| `docs/reference/runners/pi/untether-events.md` | Event mapping spec |

### CLI invocation

```bash
pi [extra_args…] --print --mode json [--provider PROVIDER] [--model MODEL] \
  [--thinking LEVEL] (--session TOKEN | --continue) < <prompt>
```

- Prompt on stdin, never in argv (#1781)
- `/reasoning` → `--thinking` (Pi's own levels, `off` to `max`); an explicit `--thinking` beats a `--model id:<level>`
  suffix (#1519)
- Resume: `--session <token>` (full session id, an older short prefix, or a session-file path); `/continue` passes `--continue`
- Package `@earendil-works/pi-coding-agent` (starts at 0.74.0). Untether checks no version; use 0.80.5 or newer, the first with `agent_settled` (#1301)
- Environment: `NO_COLOR=1`, `CI=1` (set by runner)

### JSONL events

| Event | Untether mapping |
|-------|-----------------|
| `session` | Session ID extraction, possible ID promotion, `StartedEvent(resume=session_token)` (first other event starts it if no header) |
| `tool_execution_start` | `ActionEvent(phase="started")` |
| `tool_execution_end` | `ActionEvent(phase="completed", ok=!isError)` |
| `message_end` (assistant) | Final answer + usage stored (the latest assistant message decides, so a retry's answer clears an earlier error) |
| `auto_retry_start` / `auto_retry_end` | `retrying provider` action (#460); a failed attempt's row closes ✗ when Pi retries again (#1517), and URL query values in the error are masked (#1516) |
| `compaction_start` / `compaction_end` (`auto_compaction_*` before Pi 0.66.1) | 🗜️ compaction action; `detail["compaction"]` feeds the session count (#1182) |
| `agent_end` | Outcome recorded only: Pi may still retry, compact or run queued messages (#1255) |
| `agent_settled` (Pi ≥ 0.80.5) or process exit (older Pi) | `CompletedEvent(ok=..., answer=last_text)` |

### Session ID promotion

Pi has a unique resume mechanism:
1. For new runs, Untether generates a session `.jsonl` file path
2. If a `session` header arrives with a UUID, the resume token is promoted to the full session id (#1264: a UUIDv7's 8-hex prefix collides within ~65 s)
3. `allow_id_promotion` flag ensures this only happens once
4. This gives an id resume token instead of a long path

Session path format: `~/.pi/agent/sessions/--<sanitized-cwd>--/<date>-<uuid>.jsonl`

### Tool mapping

| Tool | ActionKind | Title source |
|------|-----------|-------------|
| `bash` | `command` | `args.command` |
| `edit`, `write` | `file_change` | `args.path` |
| `read`, `grep`, `find`, `ls` | `tool` | `tool: <path>` or `tool: <pattern>` |
| (other) | `tool` | tool name |

### Error detection

- `stopReason` in `message_end`: `"error"` or `"aborted"` -> `ok=False`
- No `agent_end` received -> `CompletedEvent(ok=False, error="pi finished without an agent_end event")` (see `untether-events.md` §4.8)

### Config keys

```toml
[pi]
provider = "anthropic"   # or "openai", "google", etc.
model = "claude-sonnet-4-5-20250929"
extra_args = []
```

---

## Adding a new engine

To add a new engine runner (first check what the engine ships natively: `.claude/rules/runner-development.md` → "Native-first"):

1. Create `src/untether/runners/myengine.py`
2. Define schemas in `src/untether/schemas/myengine.py`
3. Implement `MyEngineRunner(JsonlSubprocessRunner)` with required template methods. `env()` returns the whole child
   env from `filtered_env()`, never None; model and resume values go through `utils/engine_argv.py` (#1034); add the
   CLI's "session not found" wording to `_RESUME_FAILURE_RE`
4. Export `BACKEND = EngineBackend(id="myengine", build_runner=..., cli_cmd="myengine")`
5. Register in `pyproject.toml` entry points:
   ```toml
   myengine = "untether.runners.myengine:BACKEND"
   ```
6. Add reference docs in `docs/reference/runners/myengine/`
7. Add tests mirroring existing `tests/test_*_runner.py` patterns
