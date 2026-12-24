Below is a concrete implementation spec for the **Pi (pi-coding-agent CLI)** runner.

---

## Scope

### Goal

Provide the **`pi`** engine backend so Untether can:

* Run Pi non-interactively via the **pi CLI** (`pi --print`).
* Stream progress by parsing **`--mode json`** (newline-delimited JSON). Each line is a JSON object.
* Support resumable sessions via **`--session <token>`** (Untether emits a canonical resume line the user can reply with).

### Non-goals (v1)

* Interactive TUI flows (session picker, prompts, etc.)
* RPC mode (requires a long-running process and JSON commands)
* Approvals, plan mode, AskUserQuestion, live sessions and steer: these are Claude Code features (Codex's app-server transport and Antigravity CLI have their own). Pi runs non-interactively.

---

## UX and behaviour

### Engine selection

* Default: `untether` (auto-router uses `default_engine` from config)
* Override: `untether pi`, or `/pi <prompt>` in Telegram

### Resume UX (canonical line)

Untether appends a **single backticked** resume line at the end of the message, like:

```text
`pi --session 019b2f6e-5c3a-7d41-9e8f-0a1b2c3d4e5f`
```

Notes:

* `pi --resume/-r` opens an interactive session picker, so Untether uses `--session <token>` instead.
* The resume token is the **full session id** ([#1264](https://github.com/littlebearapps/untether/issues/1264): Pi's ids are UUIDv7, so the 8-hex prefix older Untether
  versions saved was shared by every session started within about 65 s; those short tokens still resume, through
  Pi's own prefix lookup), derived from the session
  header line (`{"type":"session", ...}`) emitted to stdout in `--mode json`.
* If the path contains spaces, the runner will quote it.

### Non-interactive runs

Use `--print` and `--mode json` for headless JSONL output.

The prompt goes on stdin, which Pi documents as "prepend its contents to the first prompt" ([#1781](https://github.com/littlebearapps/untether/issues/1781)). As an argument it was
limited to 128 KiB, and Pi read a leading `-` as a flag and a leading `@` as a file to attach. A NUL character is
removed first; Pi trims blank space at either end.

---

## Config additions

Untether config lives at `~/.untether/untether.toml`.

Add a new optional `[pi]` section.

Recommended schema:

=== "untether config"

    ```sh
    untether config set default_engine "pi"
    untether config set pi.model "..."
    untether config set pi.provider "..."
    untether config set pi.extra_args "[]"
    ```

=== "toml"

    ```toml
    # ~/.untether/untether.toml

    default_engine = "pi"

    [pi]
    model = "..."               # optional; passed as --model
    provider = "..."            # optional; passed as --provider
    extra_args = []             # optional list of strings, placed before Untether's own flags
    ```

Notes:

* `extra_args` lets you pass new Pi flags without changing Untether. Unlike Claude
  and Codex, Pi has no `extra_args` deny-list.
* A `/config` or `/model` override replaces `pi.model` for that chat.
* Session files are stored under Pi's default session dir:
  `~/.pi/agent/sessions/--<cwd>--` (with path separators replaced by `-`), or
  under `$PI_CODING_AGENT_DIR/sessions/` when that variable is set. With
  `PI_CODING_AGENT_SESSION_DIR` set, they go directly in that folder: Pi 1.10.0
  looks a session id up there and nowhere else. Both variables are passed to
  the child ([#1300](https://github.com/littlebearapps/untether/issues/1300)).
* The Pi runner explicitly creates the session dir with `0o700` (rwx------) and chmods any pre-existing dir to the same mode ([#207](https://github.com/littlebearapps/untether/issues/207)) so other users on a shared host can't read Pi session JSONL. An existing `PI_CODING_AGENT_SESSION_DIR` folder keeps the permissions you gave it.

---

## Code changes (by file)

### 1) New file: `src/untether/runners/pi.py`

Expose a module-level `BACKEND = EngineBackend(...)`.

#### Runner invocation

The runner should launch Pi in headless JSON mode:

```text
pi [extra_args] --print --mode json [--provider <provider>] [--model <model>] [--thinking <level>] --session <session.jsonl> < <prompt>
```

`--thinking` carries the chat's `/reasoning` level ([#1519](https://github.com/littlebearapps/untether/issues/1519)): Pi 1.7.0 accepts `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, and Untether offers exactly those. It is passed on new, resumed and `/continue` runs (Pi applies an explicit `--thinking` to a resumed session too). A model id with a `:<level>` suffix (`sonnet:high`) still works, but Pi gives an explicit `--thinking` precedence over the suffix, so a `/reasoning` level wins; clear it with `/reasoning clear` to use the suffix. The level also appears in the footer.

The model and session token stay separate tokens: Pi's own parser (0.78.0) has no `--model=` / `--session=` form and takes the next token as the value unconditionally. Untether still refuses a dash-leading value or one with control characters before spawning ([#1034](https://github.com/littlebearapps/untether/issues/1034)).

When resuming, `<session.jsonl>` is replaced by the resume token extracted from the chat; `/continue` passes `--continue` instead of `--session`.

Pi 0.78.0 (`resolveSessionPath`) treats a `--session` value containing `/` or `\`, or ending in `.jsonl`, as a session **file**: it opens it, or creates it, relative to the run's cwd. Anything else is a session id or id prefix, looked up among existing sessions (never written). So Untether accepts only ([#1064](https://github.com/littlebearapps/untether/issues/1064), `check_pi_resume`):

- a session id in Pi's own grammar (`[A-Za-z0-9]`, then `[A-Za-z0-9._-]`, ending alphanumeric) — what Untether saves after a run (the full id) and what a resume line normally carries;
- an absolute or `~/` path to a `.jsonl` file whose real path (symlinks resolved) is inside `<PI_CODING_AGENT_DIR or ~/.pi/agent>/sessions/` or `PI_CODING_AGENT_SESSION_DIR` — what Untether hands a new run.

Everything else (`/tmp/x.jsonl`, a relative path, a URL) is refused before spawning with the plain invalid-session message, and the chat's saved session is kept. A custom `sessionDir` in Pi's own `settings.json` isn't read: a session file there resumes by id, not by path. The subprocess gets an allowlisted environment (plus the two folder variables above, `NO_COLOR=1` and `CI=1`), not Untether's full environment.

#### Event translation

Pi JSONL output is `AgentSessionEvent` (from `@earendil-works/pi-agent-core`).
The runner should translate:

* `tool_execution_start` -> `action` (phase: started)
* `tool_execution_end` -> `action` (phase: completed)
* `agent_settled` (Pi ≥ 0.80.5) or clean exit (older Pi) -> `completed`,
  using the last `agent_end`'s outcome; `agent_end` alone doesn't end the run,
  because Pi may still retry or compact (#1255)

For the final answer, use the most recent assistant message text (from
`message_end` events). For errors, if the assistant stopReason is `error` or
`aborted`, emit `completed(ok=false, error=...)`. `compaction_*` (Pi ≥ 0.66.1;
the older `auto_compaction_*` names still decode, #1239) and `auto_retry_*`
become note actions; see [Untether events](untether-events.md)
for the full mapping.

Session compaction count ([#1182](https://github.com/littlebearapps/untether/issues/1182)): a `compaction_end` that is neither `aborted` nor
carries `errorMessage` gets `detail["compaction"] = True`, and the bridge counts it
per session in `session_costs.json`. Pi reports no context % on `--mode json`
(`contextUsage` is RPC-only, `get_session_stats`, Pi 1.5.2), so the header shows the
count on its own: `done · pi · 2m 10s · step 6 · 🗜️ 1`. If Pi promotes the session id
mid-run (the supplementary `StartedEvent`), the count follows the new id, so that
session restarts at 0.

**Footer model display.** When no model override is set for the chat, Pi extracts the model name from the `message_end` JSONL event and emits a supplementary `StartedEvent` with populated `meta`. The base runner's `handle_started_event` passes this duplicate through whenever `event.meta` is truthy, and `ProgressTracker.note_event` merges meta idempotently, so the completion footer shows the actual default model instead of a blank. ([#225](https://github.com/littlebearapps/untether/issues/225))

---

## Installation and auth

Install the CLI globally:

```text
npm install -g @earendil-works/pi-coding-agent
```

The package needs Node.js 22.19 or newer. It replaces `@mariozechner/pi-coding-agent`, which npm marks as deprecated and which stops at
0.73.1 ([#1301](https://github.com/littlebearapps/untether/issues/1301)); uninstall that one first if you have it.

Untether doesn't check Pi's version. The package starts at 0.74.0; use **0.80.5** or newer, the first with
`agent_settled`. With an older Pi a run completes when the process exits.

Auth is stored under `~/.pi/agent/auth.json`. Run `pi` once interactively to
set up credentials before using Untether.

---

## Known pitfalls

* `--resume` is interactive; Untether uses `--session <path>` instead.
* Prompts that start with `-` are interpreted as flags by the CLI. Untether
  prefixes a space to make them safe.

## See also

- [Error Reference](../../errors.md) — actionable hints for common engine errors
