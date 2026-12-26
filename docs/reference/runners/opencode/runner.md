# OpenCode Runner

This runner integrates with the [OpenCode CLI](https://github.com/anomalyco/opencode).

## Installation

```bash
npm i -g opencode-ai@1
```

### Supported versions

Untether supports the **OpenCode 1.x CLI** (npm package `opencode-ai`;
tested on 1.14–1.19). **OpenCode 2.x** (the separate npm package
`@opencode/cli`, which also installs a binary called `opencode`) is **not
supported yet**: its `run` command sends prompts to a shared per-user
background service unless `--standalone` is passed, which would put the agent
outside Untether's process control (environment, working directory,
`/cancel`, stall watchdog), and its `run --format json` output is unverified.

Before each run, Untether checks `opencode --version` (once per installed
binary; an upgrade re-checks). On 2.x it refuses the run with
`🛑 OpenCode 2.x.y isn't supported yet…` and spawns nothing; the chat's saved
session is kept. To go back to 1.x:

```bash
npm uninstall -g @opencode/cli && npm install -g opencode-ai@1
```

If the version can't be read (the probe fails or prints something unexpected),
the run goes ahead and Untether logs `opencode.version.unknown`.

## Configuration

Add to your `untether.toml`:

=== "untether config"

    ```sh
    untether config set opencode.model "anthropic/claude-sonnet-5-5"
    ```

=== "toml"

    ```toml
    [opencode]
    model = "anthropic/claude-sonnet-5-5"  # optional; passed as --model
    ```

Model IDs **must** use OpenCode's `provider/model` format (e.g. `openai/gpt-5.5`,
`anthropic/claude-sonnet-5-5`); a bare model name fails. The same applies to a
`/config` or `/model` override. When `[opencode] model` is unset, Untether reads
the top-level `"model"` from `~/.config/opencode/opencode.json` and passes that
instead (it also labels the `🏷` footer).

`/config` → ⚙️ Engine & model → **Choose model** lists the models OpenCode offers
([#512](https://github.com/littlebearapps/untether/issues/512)). The source is
native: `opencode models`, with no session and no model call, run with the runner's own
command, filtered env, RAM guard and 1.x check, in the chat's project folder (OpenCode's
config can add providers per project). It takes about 3 s and is stopped after 20 s. A list
is kept for 5 minutes per folder and a failure for 30 s; ↻ Refresh reuses a list younger than
15 s, since anyone in the chat can tap it. Lines that aren't a usable
`provider/model` id are dropped. A button carries a fingerprint of its list and an index;
if the list is gone, older than 15 minutes or different, the tap is refused.

`[opencode]` has no `extra_args` or permission-mode setting: OpenCode runs
non-interactively, and approvals, plan mode, AskUserQuestion, live sessions and
steer are Claude Code features (Codex's app-server transport and Antigravity CLI
have their own, see their runner references).

## Permissions in `opencode run`

`opencode run` has no way to ask you anything, so it decides for you:

- **`ask` permissions are auto-rejected, not auto-approved.** A tool call that
  your OpenCode permission rules resolve to `ask` fails, and the model sees the
  rejection. Only `opencode run --dangerously-skip-permissions` approves them,
  and Untether never passes that flag.
- **The `question`, `plan_enter` and `plan_exit` tools are denied** in the
  sessions `run` creates, so OpenCode never asks questions or switches plan
  mode under Untether.
- OpenCode's default policy allows almost everything, so `ask` mostly comes up
  for rules you configured yourself. The built-in exceptions are access outside
  the project directory, `.env` reads and, on v1, `doom_loop`.

When the run ends on a rejected permission with no text from the model, Untether
ends it as an error and says which permission `opencode run` rejected (from its
`permission requested: …; auto-rejecting` stderr line), rather than showing
OpenCode's "The user rejected permission…" wording as the answer
([#1384](https://github.com/littlebearapps/untether/issues/1384)).

If a tool fails under Untether but works in the OpenCode TUI, look for an `ask`
rule in your OpenCode config: change it to `allow` for the tools you want
OpenCode to run unattended.

## Usage

```bash
untether opencode
```

## Invocation

```text
opencode run --format json [--session=<ses_id> | --continue] [--model=<provider/model>] [--variant=<variant>] < <prompt>
```

The session id and model are validated and joined to their flag: OpenCode 1.14.33 reads a dash-leading token after `--session` / `--model` as another flag ([#1034](https://github.com/littlebearapps/untether/issues/1034)).

`--variant` carries the chat's `/reasoning` level ([#1519](https://github.com/littlebearapps/untether/issues/1519)). OpenCode 1.19.6 describes it as "model variant (provider-specific reasoning effort, e.g., high, max, minimal)" and has no list to check against, so Untether suggests `minimal` to `max` and passes any other name through, refusing only a value that is empty, over 64 characters, starts with a dash or has whitespace or control characters (`engine_argv.check_reasoning`, joined form). It is passed on new, resumed and `/continue` runs. `opencode run --thinking` only shows thinking blocks and is not used for effort. The level also appears in the footer.

The prompt goes on stdin, which OpenCode reads when it gets no message argument ([#1781](https://github.com/littlebearapps/untether/issues/1781)). As an argument it was limited to
128 KiB, and OpenCode put quotes around it. A NUL character is removed first.
`--continue` is used for `/continue`; a reply to a message with a resume line uses
`--session`.

## Resume Format

Resume line format: `` `opencode --session ses_XXX` ``

The runner recognises both `--session` and `-s` flags (with or without `run`).

Note: The resume line is meant to reopen the interactive TUI session. `opencode run` is headless and requires a message or command, so it is not the canonical resume command.

## JSON Event Format

OpenCode outputs JSON events with the following types:

| Event Type | Description |
|------------|-------------|
| `step_start` | Beginning of a processing step |
| `tool_use` | Tool invocation with input/output |
| `text` | Text output from the model |
| `step_finish` | End of a step (reason: "stop" or "tool-calls" when present; carries cost and tokens) |
| `error` | Error event |

Any other `type` is reported as an `opencode emitted unsupported event: <type>` warning rather than dropped silently.

See [stream-json-cheatsheet.md](./stream-json-cheatsheet.md) for detailed event format documentation.

## Spawn environment ([#1241](https://github.com/littlebearapps/untether/issues/1241))

Since v0.36.2, `OpenCodeRunner.env()` spawns `opencode run` with the
[env allowlist](../../env-vars.md#env-allowlist-claudepi) (`filtered_env()`),
the `[security] env_extra_allow` / `env_extra_prefix_allow` extras, and:

- prefix `OPENCODE_` (`OPENCODE_CONFIG`, `OPENCODE_PERMISSION`, …);
- **any name ending in `_API_KEY`** (so an unrelated `STRIPE_API_KEY` in
  Untether's environment still reaches OpenCode);
- `_OPENCODE_PROVIDER_ENV`, a dated snapshot (opencode-ai 1.19.6,
  2026-11-18) of the provider names that don't end in `_API_KEY`: the 34 in
  its bundled models.dev catalogue plus the AWS, Vertex and SAP AI Core names
  its loaders read. Refresh it with each OpenCode drift check; Untether never
  reads OpenCode's catalogue at runtime;
- the shared proxy/CA tuple `env_policy.NETWORK_ENV_NAMES`
  (`NODE_EXTRA_CA_CERTS` passes by the `NODE_` prefix).

The login (`auth.json`) is found through `HOME` / `XDG_DATA_HOME`. A variable
`opencode.json` reads through `{env:NAME}` needs `env_extra_allow` unless it
is covered above. The first spawn per process logs
`env_policy.dropped engine=opencode names=[…]` (names only).

Native-first record (opencode-ai 1.19.6, 2026-11-18): OpenCode 1.x has no
documented env filter for the engine, its shell tool or its MCP servers
(local MCP servers get the engine's env plus their `environment` map), so
native is **missing** and the filter is Untether's own, on its cross-engine
spawn surface. The `opencode --version` guard still inherits the full env (it
runs no model or tools; see [#375](https://github.com/littlebearapps/untether/issues/375)).

## Known Limitations

### A session belongs to one folder

`opencode run --session=<id>` in another folder than the session's does the work in the session's own folder, but the
CLI gets none of its events, prints nothing and never exits (1.19.6). When this Untether process last ran the session
in another project, Untether refuses instead: `That session belongs to another project, /<project>…`
(`opencode.session.other_project`), and nothing starts.
Plain messages never get that far: after `/ctx set` the chat has a saved session per project and branch ([#1843](https://github.com/littlebearapps/untether/issues/1843)). It can't tell for a session from a terminal, or after Untether
restarts. The card then stays on "working"; `/cancel` it, and send `/<project>` and the resume line in one message.

### Compaction isn't shown

OpenCode compacts long sessions itself: v1 auto-compacts (the `compaction.auto` setting) and emits `session.compacted` on its server event bus, and v2 has [checkpoint compaction](https://opencode.ai/v2/docs/compaction). But `opencode run --format json` only forwards `step_start`, `tool_use`, `text`, `step_finish` and `error`, so Untether never sees a compaction. There is no `🗜️` row for OpenCode as there is for Claude Code and Pi, and no session compaction count in the header ([#1182](https://github.com/littlebearapps/untether/issues/1182); checked on 1.19.6, planned with the ACP transport in v0.36.4, #969–#974).

**Impact:** a long session still grows turn by turn until OpenCode compacts it, and each turn resends the history, so responses can slow down (a session that starts at 72k tokens can pass 77k after 4–5 prompts). Per-run token counts drop after a compaction with no explanation in the chat.

**Workaround:** start a fresh session with `/new` when response times degrade noticeably.

## See also

- [Error Reference](../../errors.md) — actionable hints for common engine errors
- [Env for Codex and OpenCode](../../env-vars.md#env-codex-opencode) — what OpenCode and its MCP servers get, and the `set -u` wrapper pattern
