# Codex runner

Untether runs Codex over one of two transports, chosen per install by `transport` in the `[codex]` (or
`[engines.codex]`) table ([#962](https://github.com/littlebearapps/untether/issues/962)):

- **`exec`** (the default): one `codex exec --json` per message. See [untether-events.md](untether-events.md) and
  [exec-json-cheatsheet.md](exec-json-cheatsheet.md).
- **`app-server`** (opt-in): one private `codex app-server --listen stdio://` per chat session (per message for cron and
  webhook runs, or with `[watchdog] live_sessions = false`), spoken to over JSON-RPC
  (stable-tier methods, `experimentalApi: false`). It counts as native despite the CLI's Experimental label
  (Nathan, 2026-11-18, DEC-1); `experimentalApi` is used only by plan-mode runs and the one run that takes a thread
  out of plan mode ([below](#plan-mode-and-questions-965)). See
  [Transports](#transports) below and the app-server section of [untether-events.md](untether-events.md#app-server-transport-962).

The engine id stays `codex` on both, resume lines (`codex resume <thread uuid>`) work across them, and a chat can
switch transport without losing its session.

| | |
|---|---|
| Tested against | codex-cli **0.180.0** for exec (2026-12-28, [#1905](https://github.com/littlebearapps/untether/issues/1905): eight new flags, all accepted only after `exec`, so Codex refuses each one in `extra_args`; before that 0.179.0, 2026-12-21, [#1695](https://github.com/littlebearapps/untether/issues/1695): flag snapshot re-taken, new `--subagents` / `--no-subagents` refused in `extra_args`, see the #209 row below) and **0.179.0** for the app-server schema (2026-12-23, [#1742](https://github.com/littlebearapps/untether/issues/1742): fixture re-derived, three added fields, nothing removed; earlier 0.177.3 for the schema, [#1664](https://github.com/littlebearapps/untether/issues/1664), 0.174.0 for exec, [#1514](https://github.com/littlebearapps/untether/issues/1514), and 0.172.0 for the schema, [#1448](https://github.com/littlebearapps/untether/issues/1448)). 0.175.0 limits `-c` to legacy keys; the ones Untether sends (`model_reasoning_effort`, `web_search`, `notify`) are still accepted (exec flag snapshot `PROBED_CLI_VERSION` in `tests/test_codex_cli_schema_drift.py`; app-server schema `PROBED_APP_SERVER_VERSION` in `src/untether/schemas/codex_app_server.py`) |

## Transports

| | `exec` | `app-server` |
|---|---|---|
| Process | `codex [extra_args] exec --json … -` per message | `codex [extra_args] app-server --listen stdio://` per chat session: an attended run stays live after its answer and takes follow-ups as new turns ([#964](https://github.com/littlebearapps/untether/issues/964), [below](#live-sessions-steer-and-compact-964)); per message with `[watchdog] live_sessions = false` and for cron / webhook runs |
| `extra_args` | the #209 guard (bypass and managed flags refused) | only `-c`, `--enable`, `--disable`, `--strict-config` (the #209 `-c` rule still applies; it also reads the key and value TOML-decoded, as Codex does, so an escaped or quoted spelling is refused too, [#1602](https://github.com/littlebearapps/untether/issues/1602)) |
| `profile` | `--profile <name>` | refused at load (`codex app-server` has no `--profile`, DEC-19) |
| Full auto | no sandbox flag (Codex's own setting) | `sandbox` omitted only when Codex's selected `[projects]` entry (from `config/read`: the first match for the cwd, then its git repo root, no parent walk, #1408) is `trusted`, else `read-only` with a ⚠️ row, repeated in a new session's final (`session_notes`), whatever `sandbox_mode` the config names or doesn't; with `sandbox_mode = "read-only"` in the config the row names that instead ([#1919](https://github.com/littlebearapps/untether/issues/1919)) (P1: a writable sandbox in an unlisted project makes Codex save it as trusted; an `untrusted` entry stays read-only too, #1581) |
| Safe | `--sandbox read-only` and `-c approval_policy="never"` | `sandbox: "read-only"` on `thread/start` / `thread/resume` |
| Ask me / Ask before writes / Auto-review ([#421](https://github.com/littlebearapps/untether/issues/421)) | refused before spawn (`codex_mode_needs_app_server`, session kept): exec can't ask | `on-request` with `workspace-write` (read-only + ⚠️ row unless Codex lists the project as `trusted`, D1, #1581) / `read-only` / `workspace-write` + `auto_review`; see [Approvals and tiers](#approvals-and-tiers-963-421) |
| Approvals, diff preview ([#963](https://github.com/littlebearapps/untether/issues/963)) | none: nobody can answer. In a writable session Codex's own reviewer may decide (since 0.180.0 often the default); in Safe nothing is granted | Telegram cards for command, file-change and permission requests; Diff preview applies |
| Unknown `permission_mode` | runs full auto, logs `codex.permission_mode.unknown` | runs read-only, logs `codex.app_server.unknown_mode_safe` once (DEC-5, fail closed) |
| Final answer | `_select_final_answer` over `agent_message` items | `agentMessage.phase = "final_answer"` |
| `/cancel` | SIGTERM | `turn/interrupt`, SIGTERM after 3 s; an idle live session is closed (stdin) |
| `% ctx` / 🗜️ row | none | `thread/tokenUsage/updated` / `contextCompaction` item (#832) |
| `/steer`, `/compact` | queued ("Codex steers on the app-server transport", #1524) / sent as text | native `turn/steer` / `thread/compact/start` (#964) |
| Plan mode, questions ([#965](https://github.com/littlebearapps/untether/issues/965)) | `/planmode on` says "Plan mode needs the app-server transport" (`off` / `clear` / `show` still work, [#1444](https://github.com/littlebearapps/untether/issues/1444)); a stored `plan` / `plan-auto` is refused before spawn with a plain message | Codex's own Plan mode, a plan card and question buttons; see [Plan mode and questions](#plan-mode-and-questions-965) |
| Before spawning | nothing | the #961 support gate (below) |

Every `thread/start` and `thread/resume` sends the tier's `approvalPolicy` and `approvalsReviewer` (`never` + `user`
for Full auto, Safe and every cron or webhook run), the cwd, the sandbox (when set) and the chat's model (`thread/resume` adds `excludeTurns: true`: Untether never reads the
history, and full-history hydration draws a deprecation warning on 0.170.0). A resumed thread restores its saved
model, so a resume with no `/model` override sends Codex's own configured model from `config/read` (`config.model`)
instead ([#1369](https://github.com/littlebearapps/untether/issues/1369)): `/model clear` then takes effect on the
next message rather than only after `/new`. Untether then compares the echo: a mismatch logs `codex.permission_mode.mismatch` and
adds a ⚠️ row. Approval requests become cards (below) and Plan mode questions become buttons (#965); any other server
request (MCP elicitation, …) is declined with one ⚠️ row.
`/continue` lists the project's most recent thread (`thread/list`, source kinds `cli`, `vscode`, `exec`, `appServer`)
and resumes it, or starts a new one with a note.

**Switching.** Set `transport = "app-server"` under `[codex]`; with `watch_config = true` the engine table is rebuilt
and the next message uses it (a run already working keeps its transport), otherwise restart. Set `"exec"` (or remove
the key) to go back. An idle app-server live session left when the transport switches to exec is closed at
once (`options_changed`) by the next message to it, which then resumes the thread on exec ([#1431](https://github.com/littlebearapps/untether/issues/1431)). Logs: `codex.app_server.ready version=…` once per binary, then `codex.app_server.*` and
`codex.rpc.*` per run.

**Context and compaction (#832, app-server only).** Each `thread/tokenUsage/updated` gives the header
`N% ctx` = `last.totalTokens / modelContextWindow` of that update (half up, clamped to 100; native, so no `~`), sent
only when it changes and never without a window. `total` is thread-cumulative and becomes the footer's five token
keys (exec's meaning; the backend declares `usage_scope = {"tokens": "thread_cumulative"}`, #850). A cancelled turn has
no final, so the bridge records its last `total` itself (`unreported_usage()`, logged as `usage.token_delta`); otherwise
the next answer would count those tokens too ([#1792](https://github.com/littlebearapps/untether/issues/1792)). A
`contextCompaction` item opens `🗜️ Compacting context…` and closes as `🗜️ Context compacted`; the count goes to
`runner.completed compactions=N`. P8 (0.170.0) found that a compaction turn reports `last` as the compaction
request's size with the breakdown zeroed, so the value after a compaction is that size until the next request
updates it. Exec gets neither: #832's exec half (reading Codex's rollout files) is won't-do under the native-first
rule (DEC-13).

**Session compaction count ([#1182](https://github.com/littlebearapps/untether/issues/1182), app-server only).** The `contextCompaction` `item/completed` row carries
`detail["compaction"] = True` (never the started row), and the bridge counts it per thread in `session_costs.json`:
the header reads `N% ctx (1)`, and the count carries over to later runs of the same thread. The deprecated
`thread/compacted` notification is not read (0.171.0 schema: "Use `ContextCompaction` item type instead"). A thread
Untether hasn't counted yet starts at 0; seeding it from `thread/resume`'s `thread.turns[].items[]` (a native source)
is a possible follow-up, not built. **Exec gap:** `codex exec --json` has no compaction event (checked on 0.170.0;
0.171.0's binary has no `context_compaction` item string, inferred), so exec chats show no count.

## Project trust ([#1240](https://github.com/littlebearapps/untether/issues/1240))

codex-cli 0.169.0+ disables an untrusted project's `.codex/` layer (config, MCP servers, hooks, rules). Exec reports
it on **stderr only**, before the JSON stream (`warning: Untrusted project-local configuration is disabled…`, checked
on 0.170.0, 2026-11-18). `CodexRunner.on_stderr_line` matches that prefix, logs `codex.project_config_untrusted` once
and emits one `⚠️` warning row right after `StartedEvent` (or before the final event if stderr arrives late). Native
signal surfaced as-is; Untether never grants trust (no `--trust`, refused in `extra_args` by #1040). On app-server
the same notice arrives as a `configWarning` and gives the same row and footer. Docs:
[project config](https://developers.openai.com/codex/config-advanced),
[`projects.<path>.trust_level`](https://developers.openai.com/codex/config-reference).

## App-server drift probe and support gate ([#961](https://github.com/littlebearapps/untether/issues/961))

Codex can print its own protocol for the installed version at no token cost:
`codex app-server generate-json-schema --out DIR` (stable tier) and the same with `--experimental`. Untether uses
that, never a version comparison, to decide whether a CLI can run the app-server transport.

- **Contract.** `src/untether/schemas/codex_app_server.py` lists what the transport depends on:
  `CODEX_APP_SERVER_USED` (client requests, notifications and server requests, each with the tier it relies on),
  `CODEX_APP_SERVER_TYPES` (payload types and `ThreadItem` variants it reads) and `CODEX_APP_SERVER_SENDS` (enum
  values it sends: approval policies, sandbox modes, reviewers, declines, `ModeKind`). Later phases add their own.
- **Subset.** `runners/codex_app_server.schema_subset()` reduces both bundles to `{key: {tier, names}}`: a method's
  params (`params.*`) and response (`result.*`) property names, a type's properties, an enum's values. Anything in
  the stable bundle is `S`; anything only in the experimental bundle is `E`.
- **Fixture.** `tests/fixtures/codex_app_server/schema-subset-0.179.0.json` (codex-cli 0.179.0, 2026-12-23, [#1742](https://github.com/littlebearapps/untether/issues/1742); [#1448](https://github.com/littlebearapps/untether/issues/1448) added `subAgentActivity` on 0.172.0), written
  by `scripts/codex_app_server_schema_subset.py`. `tests/test_codex_app_server_schema.py` (CI) checks the contract
  against it; `tests/test_codex_app_server_drift.py` (lba-1 only) regenerates both bundles from the installed CLI and
  fails when a fixture method, field, variant or enum value is removed or changes tier. The same file runs one
  JSON-RPC handshake: `initialize` succeeds, `collaborationMode/list` is refused without `experimentalApi`, and the
  process exits within 5 s of stdin closing. It never calls `thread/start` or starts a turn.
- **Gate.** Before the first app-server spawn per binary (path + mtime, so a Codex update re-checks),
  `codex_app_server_support()` generates both bundles in a temp dir (~0.2 s each, removed afterwards) and checks every
  `CODEX_APP_SERVER_USED` method is present at its tier. A missing method, a stable one now experimental-only, or a
  CLI that can't generate the schema refuses the run before spawn with one `completed_error` carrying
  `usage[PRESPAWN_BLOCKED_KEY] = "codex_app_server_unsupported"` (the saved session is kept). The message names the
  installed version, the tested minimum (codex-cli 0.169.0) and the fallback `transport = "exec"`. A probe that
  can't run (timeout, OS error) isn't cached. Logs: `codex.app_server.ready version=…` once per binary,
  `codex.app_server.unsupported`, `codex.app_server.probe_failed`. The exec transport never runs the gate.

After a Codex upgrade on lba-1: `uv run pytest tests/test_codex_app_server_drift.py tests/test_codex_cli_schema_drift.py -v -rs`
(a skip on lba-1 counts as a fail). On drift, re-derive the fixture with the script, bump `PROBED_APP_SERVER_VERSION`
and review the transport before the next rc.

## Spawn environment ([#1241](https://github.com/littlebearapps/untether/issues/1241))

Since v0.36.2, `CodexRunner.env()` spawns `codex exec` with the [env allowlist](../../env-vars.md#env-allowlist-claudepi)
(`filtered_env()`), the `[security] env_extra_allow` / `env_extra_prefix_allow` extras, and Codex's own extras:
prefix `CODEX_` (`CODEX_HOME`, `CODEX_SQLITE_HOME`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`, `CODEX_CA_CERTIFICATE`),
`RUST_LOG`, `DBUS_SESSION_BUS_ADDRESS` (keyring credential store), the OpenAI workload-identity names and the shared
proxy/CA tuple `env_policy.NETWORK_ENV_NAMES`. The ChatGPT login is found through `HOME` (`~/.codex`). The #962
app-server child must reuse `_CODEX_ENV_EXTRAS` / `_CODEX_ENV_PREFIXES`, never a second list. The first spawn per
process logs `env_policy.dropped engine=codex names=[…]` (names only).

Names Codex reads under a user-chosen name (`model_providers.<id>.env_key`, MCP `env_vars`, `bearer_token_env_var`,
`env_http_headers`) can't be listed, so they need `env_extra_allow`. Codex already starts stdio MCP servers with a
minimal env of its own, so MCP needs no Untether work.

Native-first record (codex-cli 0.170.0, 2026-11-18): Codex's `shell_environment_policy` (`inherit`, `filters`, `set`,
`ignore_default_excludes`) is **partial** for this job. It is the user's own config, filters only what Codex's shell
commands see (not the Codex process, hooks or `notify`), and its default `inherit = "all"` keeps KEY/SECRET/TOKEN
names. Untether doesn't override it with `-c`; it stays the user's second layer, and Untether's filter only limits what
Untether hands to Codex, as for Claude, Pi and Antigravity. The spawn environment is Untether's own cross-engine
surface. `/auth codex`'s `codex login` and `/stats auth`'s `codex login status` get the same filtered env ([#1582](https://github.com/littlebearapps/untether/issues/1582)).
Not covered: the `codex --version` and schema-probe calls still inherit the full env (they run no model or tools; see
[#375](https://github.com/littlebearapps/untether/issues/375)).

Native-first record (codex-cli 0.174.0, re-checked on 0.177.3, 2026-12-12, [#1655](https://github.com/littlebearapps/untether/issues/1655)):
`codex login --device-auth` deletes `$CODEX_HOME/auth.json` within half a second of starting, before any code is
redeemed (seen with a scratch `CODEX_HOME`), and `codex login --help` offers no mode that keeps the old sign-in until
the new one succeeds (only `--with-api-key`, `--with-access-token`, `--device-auth` and `status`). **Gap**, so
`/auth codex` adds its own guard: `codex login status` (exit 0 = signed in) decides whether to ask for
`/auth codex confirm`, and a 0600 `auth.json.untether-backup` beside `auth.json` is put back unless the flow exits 0.
A keyring credential store (`cli_auth_credentials_store`) isn't backed up.

## Approvals and tiers (#963, #421)

App-server only. Checked against codex-cli 0.171.0 (schema, source, and the token probes P-A and P-B, 2026-11-23).

| Tier (stored) | `approvalPolicy` | `sandbox` | `approvalsReviewer` |
|---|---|---|---|
| Full auto (`auto` / none) | `never` | omitted if Codex lists the project, else `read-only` | `user` |
| Safe (`safe`) | `never` | `read-only` | `user` |
| Ask me (`ask`) | `on-request` | `workspace-write` if Codex lists the project, else `read-only` + ⚠️ row | `user` |
| Ask before writes (`ask-writes`) | `on-request` | `read-only` | `user` |
| Auto-review (`review`) | `on-request` | as Ask me | `auto_review` |
| Plan first (`plan`, `plan-auto`, #965) | `on-request` | `read-only` | `user` |
| any tier, cron or webhook run | `never` | per tier | `user` |

- **Requests.** `item/commandExecution/requestApproval`, `item/fileChange/requestApproval` and
  `item/permissions/requestApproval` are deferred by the peer (`codex_rpc.DEFER`) and posted as a card
  (`runners/codex_approvals.py`): "Permission Request [codex] - Run command", "Network access to `host`", "Send input
  to a running command", "Edit files" or "Extra permissions", with "(sub-agent)" when the request's `threadId` isn't
  the run's. A command card always shows `params.command`, the string that runs (redacted); Codex's `commandActions`
  parse is only an extra "Codex reads it as" line. File cards take the diff from the `fileChange` item
  (`item/started`, refreshed by `item/fileChange/patchUpdated`), cached by item id from any thread before the
  sub-agent filter; P-B saw `item/started` about 5 ms before the request. Diff preview off shows the paths only.
  The request itself carries no change, so one with nothing recorded is declined with a ⚠️ row instead of a card
  (`codex.app_server.approval_unreviewable`, [#907](https://github.com/littlebearapps/untether/issues/907)). That
  happens when either notification was over Untether's 10 MB line limit: it is dropped, and so is every change recorded
  before it, because the item it was for is unknown. Recorded changes last until their item completes (newest 32), not
  until the main turn ends, since a sub-agent can outlive it. An item recorded with no changes keeps its card only when
  the request has a `grantRoot` to show.
- **Long file cards and reasons ([#1823](https://github.com/littlebearapps/untether/issues/1823), [#1816](https://github.com/littlebearapps/untether/issues/1816)).** Past 2,600 UTF-16 units the diffs are dropped and every path is
  listed, deletions and paths outside the project first. If even the paths don't fit, the card says how many files are
  missing and offers only Deny and Stop (`decisions` has no `approve` or `session`, so a stale tap can't send one). A
  move's trailing `Moved to: <path>` line is Codex's own and isn't previewed ([#1819](https://github.com/littlebearapps/untether/issues/1819)). Every card has a `Reason:`
  line: Codex's `reason`, masked, else a sentence saying it gave none. A host is shown whole, and when the
  `📌 Always allow` button shortens the rule it saves, the card shows the whole rule ([#1816](https://github.com/littlebearapps/untether/issues/1816)).
- **Buttons.** ✅ Approve = `accept`, 🔁 Allow for session = `acceptForSession` (Codex keeps it in memory for each
  file path, command or host until its process ends; a file card's button names the file or the number of files,
  [#1763](https://github.com/littlebearapps/untether/issues/1763)), 📌 Always allow `<prefix>` / `<host>`
  (saved on this host) = `acceptWithExecpolicyAmendment` / `applyNetworkPolicyAmendment` (Codex writes
  `$CODEX_HOME/rules/default.rules`), ❌ Deny = `decline` (always offered, D2), 🛑 Stop = `cancel` (the turn ends and
  the final says to tell Codex what to do differently). Which buttons show comes from `availableDecisions` when Codex
  sends it, else from Codex's own default set. Permissions: Approve and session grant only what the card shows; Deny
  grants nothing.
- **Answers.** `CodexResponder` (engine `codex`, `ia:` prefix) writes the answer from the tap through the peer's
  locked write. `serverRequest/resolved` closes the card with the answer, or withdraws it ("⏹️ Withdrawn by Codex")
  when Codex dropped it unanswered, or "⏹️ Cancelled" when it was dropped because Untether interrupted the turn
  (`/cancel`, `/new`, time limit: `interrupted_turn`, #1689; `serverRequest/resolved` carries no reason, 0.179.0). Cards still open at `turn/completed` are retired, and the run's end drops the
  session, so a late tap writes nothing. There's no deadline: Codex has none for these requests.
- **Auto-review.** `item/autoApprovalReview/started|completed` give 🛡️ rows (allowed, denied with the rationale,
  timed out, stopped); no card, no push. `guardianWarning` gives a ⚠️ row. `codexErrorInfo: "tooManyDenials"` (with
  `auto_review.circuit_break_action = "strict"`) gets a hint naming Ask me.
- **Unattended.** Cron and webhook runs send `never`. A request that still arrives is declined by the peer, with one
  🔒 row, `permission.unattended_deny` and `usage["unattended"]` for the footer (#835 posture).
- **P-A (0.171.0).** `on-request` + `workspace-write`, trusted scratch repo: a `curl` retry outside the sandbox asked
  with `kind: "command"`, a `reason`, `proposedExecpolicyAmendment` and `availableDecisions: ["accept",
  {acceptWithExecpolicyAmendment}, "cancel"]` on a stable connection, and no `networkApprovalContext`. The unlisted
  `decline` was accepted: `serverRequest/resolved` came at once, the item completed `declined`, and the turn went on
  to `completed`. `cancel` wasn't exercised (the model didn't ask again), so Stop's end-of-turn behaviour rests on
  the schema text ("the turn will also be immediately interrupted") until CX-12.
- **P-B (0.171.0).** `on-request` + `read-only`: `acceptForSession` on the first `apply_patch` let the second edit to
  the same file through without a request. No `patchUpdated` was sent. `add` diffs are the file content; `update`
  diffs are a unified hunk.

## App-server cancel and resume failures

`/cancel` on an app-server run sends `turn/interrupt {threadId, turnId}` and keeps reading the same buffered stdout
reader until `turn/completed` (any status: `interrupted`, or a finish that won the race; an error answer such as
`no active turn` is ignored), then closes stdin so Codex exits by itself. It runs shielded and bounded at 3 s; if the
bound runs out, the base teardown's SIGTERM is the fallback. A cancel before the turn id is known (during the
handshake) is a plain teardown. Logged as `codex.app_server.interrupt ok=… elapsed_s=… open_items_closed=…`. The base
`run_impl` closes the reader in the run's own task (`aclosing`), so a cancel that lands in the bridge rather than in
the read (a stalled Telegram send, #614) interrupts the same way.

A failed `thread/resume` ends the run with Codex's own text (`no rollout found for thread id …`, `invalid session id:
…`) inside `codex app-server thread/resume failed: …`, which `_resume_failure_clears_session` matches. Resume tokens are
the thread UUIDs on both transports, so a chat can switch transport and keep its session.

## Live sessions, steer and `/compact` ([#964](https://github.com/littlebearapps/untether/issues/964))

App-server only; exec is unchanged. Kill switches: `[watchdog] live_sessions = false` (every engine) or
`transport = "exec"` (Codex only).

- **Live session.** An attended app-server run keeps its `codex app-server` process after the first
  `turn/completed` (the run's final goes out as usual). `live_sessions._CodexLive` is the `LiveSessionBackend`; the
  registry entry is the run's own state in `_RUNS_BY_THREAD`. A follow-up (queue mode, or a steer while idle) goes in as
  a new `turn/start` carrying only `threadId`, `input` and `clientUserMessageId` (never a sandbox), and is delivered as
  a follow-up turn with its own progress message and final (`codex.live_session.injected`,
  `turn_started reason=followup`). A turn Codex starts by itself (a goal) is `reason=unknown`: headed
  "🔔 Codex continued" and sent as a reply to the turn before it (`detail.origin_turn`,
  [#1791](https://github.com/littlebearapps/untether/issues/1791)). Writable tiers re-read
  `config/read` before each follow-up and close on a trust, sandbox or model change (`trust_changed`).
- **Closing.** See the idle-close row below. Every close logs `codex.live_session.stdin_closed reason=…` then
  `codex.live_session.closed quarantined=False`; the next message resumes the thread (`thread/resume`). A process that
  exits between turns gives `codex.live_session.died_unexpectedly` and the bridge's `⚠️ The Codex session ended
  unexpectedly` notice.
- **Steer.** A message for a running turn goes in with `turn/steer {threadId, expectedTurnId, input,
  clientUserMessageId}` (`codex.app_server.steer_accepted`, then `steer_delivered` when Codex echoes the
  `userMessage` with that `clientId`, which gives the `↪️ steer received` row). A refusal (`no active turn`, a turn id
  mismatch, a compact or review turn) logs `codex.app_server.steer_refused` and queues with "The current run is ending".
  A steer Codex took but hadn't echoed when the turn stopped is lost ([#1876](https://github.com/littlebearapps/untether/issues/1876)): `_note_unread_steers`
  hands it to the bridge's `not_run` notice (shared with Antigravity) at the turn's end, "Codex stopped before it read
  this message — please send it again" (`codex.steer.not_run`). An answer to an async question too, from its card or by
  `/steer`, also when the turn completed. After `/cancel`, `/new` or a time limit the session's end says it, as before,
  but not for one that Codex echoes while the turn is being interrupted (`_note_late_read`). One that Codex accepts just after
  its turn ended (`late_steers`) is reported when that acceptance comes ([#1911](https://github.com/littlebearapps/untether/issues/1911)).
  A steer sent but never answered is reported steered and never queued twice. When the chat's options or folder no
  longer match the ones the run started with (`steer_options_match`), nothing is sent: `options_changed`, the message
  queues ([#1824](https://github.com/littlebearapps/untether/issues/1824)).
- **`/compact`.** A bare `/compact` (or `/compact@bot`) with a saved session sends `thread/compact/start` instead of
  `turn/start` (`codex.app_server.compact_started`, no preamble); in a live session it is injected like a follow-up.
  The compaction's completion renders `🗜️ Context compacted (manual)` with no token figure. No session: "Nothing to
  compact" before anything spawns. `/compact <text>` is an ordinary prompt.
- **Waiting flags.** `thread/status/changed` `activeFlags: [waitingOnApproval]` makes the stall watchdogs treat an
  open approval as an expected wait (`subprocess.approval_pending source=watchdog`, no `liveness_stall`); a `sleep`
  item shows `⏳ sleeping …` and its deadline counts as an expected wait too.

## Plan mode and questions ([#965](https://github.com/littlebearapps/untether/issues/965))

App-server only. Checked against codex-cli 0.171.0 (schema, the P7 frames in
`tests/fixtures/codex_app_server/p7-plan-frames-0.171.0.jsonl` and `p7-question-frames-0.171.0.jsonl`, and dev-bot
runs, 2026-11-28). Exec has no mode control: `/planmode on` (or a bare toggle) there answers "Plan mode needs the
app-server transport", while `off`, `clear` and `show` still work so a leftover override can be dropped
([#1444](https://github.com/littlebearapps/untether/issues/1444)). A stored `plan` / `plan-auto` is refused before spawn
as a plain message (`codex_mode_needs_app_server`, session kept).

- **Modes.** `/planmode on` (or `/config` → Approval policy → **Plan first**) stores `plan`, `/planmode plan-auto`
  stores `plan-auto`, `/planmode off` clears the override (back to the TOML default), `show` names the mode and a bare
  `/planmode` toggles. Both run the Ask before writes triple, footer `plan first` / `plan first (auto)`, so a step that
  needs more than reading still raises an approval card.
- **Connection.** `build_args` decides before spawn. A plan run, or the one run that resets a plan-touched thread,
  sends `initialize.capabilities.experimentalApi: true` (`codex.app_server.initialized experimental=True`) and also
  opts out of `turn/moderationMetadata` and `thread/readState/changed`. Every other run stays stable (DEC-1, DEC-3
  revised = D1).
- **Plan turn.** Every `turn/start` carries `collaborationMode {mode: "plan", settings: {model, reasoning_effort,
  developer_instructions: null}}` (`null` = Codex's own Plan template). `thread/settings/updated` and the resume echo
  are read for `collaborationMode.mode` only (`codex.app_server.thread_settings mode=plan`); they carry the whole
  template, so neither is logged. The preamble is skipped (`preamble.skipped reason=codex_plan_mode`). The completed
  `plan` item's text is the final when the turn has no final-answer message. `turn/plan/updated` gives one `📋 Plan`
  checklist row per turn (`✓ ▸ ·`) when the model sends it; P7 saw none on `gpt-6.1-sol`.
- **Plan card.** After an attended plan turn with a `plan` item, "📋 Codex's plan is ready — <first plan line>" posts
  after the final (`codex.plan.card auto=False`) with ✅ Approve Plan / ❌ Deny / 💬 Keep planning. It uses
  Antigravity's card store and `agy_plan:` callback (`utils/antigravity_plan.py`, `engine="codex"`; taps log
  `antigravity.plan.decision decision=approve|deny|discuss engine=codex`). Approve checks the project hasn't moved,
  then queues "Implement the plan." on the same thread in **Ask me** (D2); that run's final starts "📋 Plan (approved)
  — <title>". Deny runs nothing; Keep planning leaves the card, and the next message (or any reply to the card) goes to the plan's own thread and project, in the chat's current mode: it plans again while plan mode is on (#1829). A newer plan on the thread
  retires the older card (`review_card.retired`, #1074); so does any other run on the thread, such as one after
  `/planmode off`, and `/new` in the chat or topic (text `No longer current`, #1474). Any later turn of a live session retires it too, before it's written, and from a
  message's arrival until then the card is on hold; the approved run checks that no turn or newer plan came since the
  tap (`approval_stands`, else `antigravity.plan.approval_outdated` and nothing runs, #1822). In a chat or topic that is
  stricter than Ask me by now (Safe, Ask before writes) the card has no buttons (`codex.plan.card refused=True`, asked
  again as it is sent), and an Approve is refused at the tap, after waiting for a mode change that was sent before it
  (`antigravity.plan.tap_refused reason=stricter_mode`, #1962). A switch after the tap doesn't stop the approved run. No `plan` item (Codex just answered): no card, no note.
- **plan-auto.** Unless the chat is stricter by now, a newer message waits or the turn ended before Codex read an answer or steer ([#1874](https://github.com/littlebearapps/untether/issues/1874)), the card posts already approved ("✅ Plan approved (auto)", no buttons; `codex.plan.card auto=True`,
  `codex.plan.auto_approved`) and the bridge queues the same run with no tap (`codex.plan.auto_enqueued`).
- **Leaving plan mode (D1).** Codex saves the mode on the thread (P7), so a plain `turn/start` after a plan turn plans
  again. `_PLAN_THREADS` (in memory) marks a thread once it has planned. The next non-plan run on it (the Approve run,
  or any message after `/planmode off`) opens an experimental connection once, sends `collaborationMode {mode:
  "default"}` (`codex.app_server.plan_mode_reset`, then `thread_settings mode=default`) and unmarks it. Its
  `reasoning_effort` outranks Codex's config, so with no level set in the chat it carries `config/read`'s
  `model_reasoning_effort` ([#1790](https://github.com/littlebearapps/untether/issues/1790)); a plan turn sends null. A
  `thread/resume` with no `sandbox` keeps the thread's saved one (the plan turn's `read-only`). So where Full auto would
  omit it, the reset run names Codex's own default: `config/read`'s `sandbox_mode`, else `workspace-write` for a
  trusted project, else `read-only`. A live session on a stable connection can't switch the mode, so a marked thread
  closes it (`options_changed`) and the message resumes on a fresh process.
- **Lost marker.** After a restart, `/continue` or a thread planned in the Codex TUI, a stable resume whose echo says
  `mode: plan` runs that one turn as a plan turn (the chat's tier still applies, and the Plan template doesn't change
  files). It adds one ⚠️ row, "This Codex thread was still in Plan mode, so this turn planned instead of acting; send
  your message again" (`codex.app_server.plan_mode_stuck`), and marks the thread so the next run resets it.
- **Exec.** Exec can't send a collaboration mode, so after switching a plan-touched chat to `transport = "exec"`, send
  `/new`. A thread this Untether process saw planning (`_PLAN_THREADS`) says so on every exec run
  (`codex.exec.plan_mode_stuck`, [#1880](https://github.com/littlebearapps/untether/issues/1880)): a ⚠️ row, and the same line under the final
  (`usage["session_notes"]`, shared with the read-only rows of #1521 and #1866, [#1551](https://github.com/littlebearapps/untether/issues/1551)).
  After a restart, or for a thread planned in the Codex TUI, exec can't tell: its events don't name the mode. The
  marker is set when the plan `turn/start` is sent and taken back if Codex refuses it, unless the thread was planning already ([#1912](https://github.com/littlebearapps/untether/issues/1912)).
- **Questions.** The blocking tool is offered only in Plan mode (`item/tool/requestUserInput`; `default_mode_request_user_input` is off).
  In an attended run with Ask mode on (`/config` → **Questions**) the request goes to the shared ask
  keyboard: up to 3 questions, up to 4 option buttons each plus "Other (type reply)", titled `<header>: <question>`
  (`codex.app_server.question`). A tap or typed reply goes back as `{answers: {<id>: {answers: [..]}}}`
  (`codex.app_server.question.answered`, lengths only) and the row closes `❓ answered`. `serverRequest/resolved`
  before an answer gives "❓ question withdrawn — Codex stopped waiting".
- **Async questions ([#1688](https://github.com/littlebearapps/untether/issues/1688)).** From codex-cli 0.177 the Plan
  mode tool list offers `request_user_input_async` up front, and the model uses it rather than the blocking tool (seen on
  0.177.4 and 0.179.0, `gpt-6.1-sol`). Codex answers the tool `{"accepted": true}` at once and sends the question as an
  `agentMessage` item with `delivery: "async"` and `questions: [{title, options}]` (stable schema fields; `text` is the
  title plus `- option` lines, phase `final_answer`). No server request comes; the reply "arrives asynchronously as a
  new user message". Untether keeps that text at the top of the final, so a later `final_answer` ("choose … above") can't
  hide it. One question with options, in an attended run with Ask mode on, also gets a card after the final, "❓ Codex
  asked — <title>", with one button per option (up to 4, then "+N more in the message above: type your answer.",
  [#1712](https://github.com/littlebearapps/untether/issues/1712); `codex.app_server.async_question card=True`, `options` is the real count, `buttons` those shown). It shares the
  plan card's store and callback (`agy_plan:a<i>:<id>`, originator check included). A tap resumes the thread with the
  option as the next message through the same queue as Approve (a warm session takes it as a follow-up:
  `codex.live_session.injected`), logs `antigravity.plan.decision decision=answer` and edits the card to "✅ Sent to
  Codex: <option>". A typed reply also answers, and any later run on the thread retires the card ("No longer current").
  Several questions, a free-text question, cron/webhook runs and Ask mode off get the text only (typed reply). The
  blocking `item/tool/requestUserInput` path above is unchanged.
- **Codex waits inside the turn ([#1850](https://github.com/littlebearapps/untether/issues/1850)).** Codex often goes on after the tool call: the default model sleeps
  ("sleeping 720m") until a user message comes, in any permission mode. So in an attended run with Ask mode on
  the question gets its card the moment the item completes: the same shared ask keyboard as the blocking tool
  (`_ask_card`; `codex.app_server.question method=request_user_input_async`), with the usual push and the usual rules for typed
  answers. All questions of the message are on it, free text too. The answer goes into the open turn as `turn/steer`
  (`codex.app_server.async_question.answered outcome=…`, length only), whatever the chat's Follow-up setting is, because
  a queued message would wait for the turn that waits for it. It's the bare answer, or `Q: … / A: …` when Codex has
  more than one question open. When Codex echoes the steer the row closes `❓ answered` and the question leaves the final. If the
  turn ends first, the row reads "❓ no answer before the turn ended" and the final and card above follow, so it is
  asked in one place at a time. A steer that is refused, or not echoed by the turn's end, counts as not answered. A refused typed
  answer isn't passed on as a prompt (the chat may be on another run): the reply says to send it again. The wait for
  Codex's confirmation (up to 5 s) runs off the update loop; the answer is recorded and the question closed first.
  `/steer <answer>` closes the card too when one question is open; with several, it closes none.
  Codex sets no waiting flag for this tool, so `oldest_question_wait` tells the bridge: the usual reminder after 10
  minutes, then every 30, whatever Codex does meanwhile ([#1928](https://github.com/littlebearapps/untether/issues/1928)).
  While such a question is open, a steer (a voice note too) is refused for anyone who may not answer it
  (`approver_user_ids`, `approval_originator_only`; `approval_originator.answer_refusal`, shared with typed answers).
  From the moment a `/cancel`, `/new` or time limit is handled, the run's questions and approvals take no answer any more,
  on every engine (`registry.request_stopping`), though Codex can take seconds to end the turn. The next message is a prompt.
- **Secret questions.** For a question marked `isSecret`, the typed reply is never echoed ("Answer sent to Codex."),
  logged or shown on a row (`❓ answered (hidden)`), and leaves Untether's stores once sent. The user's own message
  stays in the chat.
- **No one to ask.** Cron and webhook runs answer `{answers: {}}` with the #835 🔒 row; Ask mode off answers the same
  with a quiet ❓ note. Codex then carries on with its best judgement. The async tool takes no such
  answer, and the default model can sleep for 12 hours after it, so the runner sends one `turn/steer` (`_nobody_answers`):
  nobody can answer, use your best judgement, say what you assumed, and leave out a step that could do harm that can't be
  undone ([#1882](https://github.com/littlebearapps/untether/issues/1882)). Same rows as above, and the question stays in the final. The steer
  is dropped if that turn is over or being cancelled by the time it can be written. Sub-agents can't ask (0.180.0).
- **Exec.** `codex exec` offers the async tool too, in every run, and takes no steer. It gets `-c
  features.sleep_tool=false`, so the turn ends after the question; the runner keeps the question in the final
  (`turn_questions`), and the user's reply resumes the thread. Codex refuses to start on a feature name it doesn't know,
  so the flag is only passed when `codex features list` names it (`knows_feature`, cached per binary). It comes before
  `extra_args`, so the user's own `-c` wins ([#1882](https://github.com/littlebearapps/untether/issues/1882)).
  Without the sleep tool Codex often waits with a timer in its code tool instead, or for agents it doesn't have. Once it
  has done nothing else for 15 s, the runner stops the process with
  SIGTERM, which saves the thread, and the question is the run's answer, with a ⚠️ line that Untether ended the run
  (`_QuestionWait`, `codex.exec.question_wait_ended`, `usage["session_notes"]`). A command, tool or sub-agent still at
  work never counts as waiting. The 15 s need a timer that exec shows as open. The limit is 15 min wherever Codex may be
  at work: a timer after it worked on or said something since it asked (it may look at that again after each timer), a
  `wait` that returned (its cell may have ended while Codex was thinking), and any silence. Silence can't be told from
  writing: exec shows a cell as completed when it only yields, a `wait` not before it returns, and nothing while Codex
  thinks or writes (110 s for 21,000 characters; 15 of 7,700 steps in a week took over 75 s, the longest 223 s). `codex exec
  resume` reports no `tool_call` items at all (0.180.0: only `thread/start` gets `experimental_raw_events`), neither the
  question tool nor a timer. There a `final_answer` message that doesn't end the turn is taken for the question, always
  with the long limit, and is kept in the final. After 15 s without an event the card gets a ❓ row with the question
  (`_question_row`). A shell `sleep` counts as work ([#1933](https://github.com/littlebearapps/untether/issues/1933)).
- **Unattended plan runs.** A cron or webhook run in `plan` posts the plan as its final with no card and a 🔒 footer
  (`permission.unattended_deny reason=plan_mode`) whose hint names `permission_mode = "auto"`.
- **Not built.** A fresh-thread "clear context and implement" (`thread/prepareApprovedPlan`, DEC-17),
  `collaborationMode/list`, and the blocking question tool outside Plan mode (the async tool isn't tied to it).

## Native-vs-custom register

What the Codex runner builds itself, and why (native-first rule, step 4). Checked against codex-cli 0.170.0; the #963
/ #421 rows, the #965 rows and the usage, catalogue and web-search rows against 0.171.0.

| Piece | Kind | Checked | Why custom / notes |
|---|---|---|---|
| App-server transport | native by exception | 0.170.0, 2026-11-18 (DEC-1) | The CLI still labels `codex app-server` Experimental (fails the "not marked experimental" test); Nathan accepted it. Stable-tier methods, `experimentalApi: false`, except plan mode (#965, next row) |
| Experimental connection for plan mode ([#965](https://github.com/littlebearapps/untether/issues/965)) | native by exception | 0.171.0, 2026-11-28 (DEC-1, DEC-3 revised = D1) | Only `turn/start.collaborationMode` selects Codex's Plan mode, and it is experimental (fails "not marked experimental"; the TUI's presets are client-side). Opt-in is per connection, so only `plan` / `plan-auto` runs and the one run that resets a plan-touched thread send `experimentalApi: true`; the drift test pins `collaborationMode` at tier E |
| One app-server process per chat session ([#964](https://github.com/littlebearapps/untether/issues/964) 964-3b, was per run under DEC-4) | native long-lived session, custom lifecycle | 0.171.0, 2026-11-27 | Codex keeps a thread loaded for as long as the process runs and takes any number of `turn/start`s, so an attended run stays live after its first `turn/completed`. When to close it is Untether's (Codex has no idle policy): see the idle-close row. Stdio exit on stdin close is about 0.1 s |
| Follow-up queue ([#964](https://github.com/littlebearapps/untether/issues/964), D7) | custom (Untether-side) | 0.171.0, 2026-11-26 | Codex's own `thread/queue/*` is experimental, so a follow-up waits in Untether's scheduler and goes in with `turn/start` once the session is idle (`inject_when_idle`, the same seam as Claude); a message while a turn runs is steered (Follow-up = steer) or waits |
| Idle close, caps and kill switches ([#964](https://github.com/littlebearapps/untether/issues/964), D1, D5, D11) | custom (policy, shared with Claude) | 0.171.0, 2026-11-27 | No native idle timeout. Closes after `[watchdog] post_result_limbo_grace` (60 s, `idle_no_tasks`), at `live_session_max_s` (4 h; a running turn may finish, up to 30 min, `abs_cap_deferred`), on `/cancel`, `/new` (both log `reason=cancel`: `/new` goes through the cancel path), restart drain, options or cwd change (`options_changed`; re-checked under the session lock just before a queued follow-up is written, [#1433](https://github.com/littlebearapps/untether/issues/1433)), a transport hot reload to exec (`options_changed`, [#1431](https://github.com/littlebearapps/untether/issues/1431)), an `extra_args` hot reload (the spawn's arguments differ from the rebuilt runner's, `options_changed`, [#1450](https://github.com/littlebearapps/untether/issues/1450)) and a trust change (`trust_changed`). A pending approval pauses the idle timer. Cron and webhook runs are never kept live (their `approvalPolicy: never` must not take a chat follow-up). Off: `[watchdog] live_sessions = false` or `transport = "exec"` |
| No hold for background terminals ([#964](https://github.com/littlebearapps/untether/issues/964), D3) | gap (recorded) | 0.171.0, 2026-11-26 (964-0 P9) | The stable API can't list a thread's background terminals (that needs `experimentalApi`), and closing stdin kills them (P9: the server exits in 0.11 s and takes `sleep 300 &` with it). So the idle close doesn't wait for them, unlike Claude's background-task hold. A hold is [#967](https://github.com/littlebearapps/untether/issues/967) |
| Cancel | native: `turn/interrupt` (stable) | 0.170.0, 2026-11-19 | SIGTERM only as the fallback when the turn doesn't end within 3 s |
| Goal at a stop or a stricter mode ([#1980](https://github.com/littlebearapps/untether/issues/1980), [#1981](https://github.com/littlebearapps/untether/issues/1981)) | native: `thread/goal/set` `status: paused`, `thread/goal/get`, `thread/goal/updated` (stable) | 0.180.0, 2027-01-02 (live, both transports) | An interrupt leaves the goal active, and `thread/resume` goes on with it. Through the run's own process about 30 ms, before the interrupt. Exec takes no requests: a short-lived app-server (`codex_reads.pause_goal`, 2 to 3 s, no tokens) pauses it once the process is gone, before the cancelled card (at most 15 s), and holds the session and the folder meanwhile ([#1991](https://github.com/littlebearapps/untether/issues/1991)). The same helper serves a `/cancel` with no run at work ([#1993](https://github.com/littlebearapps/untether/issues/1993)). A goal's turn that starts after the switch is interrupted (app-server) or stopped with its process (exec). Not covered: a goal in a CLI without app-server on exec |
| Closing items Codex leaves open after an interrupt or a failed turn | custom | 0.170.0, 2026-11-18 (Δ D19) | No native signal: an interrupted `commandExecution` never gets `item/completed`. A failed turn's open rows are closed (`ok: false`, `failed` / `cancelled`) before the error final; on `/cancel` the bridge has stopped reading, so they're only counted in the log |
| Writable tiers read-only in an untrusted project (Full auto, Ask me, Auto-review) | custom (policy) | 0.170.0, 2026-11-19 (P1, DEC-7); 0.171.0, 2026-11-23 (D1) | Codex saves `trust_level = "trusted"` for an unlisted project when a thread starts there with a writable sandbox, sent or inherited. Untether never grants trust, so it sends `read-only` unless the entry Codex selects is `trusted` (an `untrusted` entry, a project the user declined, is read-only as well, [#1581](https://github.com/littlebearapps/untether/issues/1581); there Auto-review also sends the native `approvalsReviewer: "user"` instead of `auto_review`, because Codex's reviewer approved an out-of-sandbox write by itself, [#1675](https://github.com/littlebearapps/untether/issues/1675)); unknown or missing config fails closed. `config/read` and `thread/start` have no trust field (0.171.0 schema), so Untether mirrors Codex's lookup (`selected_project_entry`, #1408): `ProjectTrustLookup::from_paths` order (canonical cwd, cwd, canonical repo root, repo root), first key present wins even with no `trust_level`, no parent walk. The repo root mirrors Codex's own filesystem walk (`git-utils/src/trust.rs` `resolve_root`: nearest `.git`, skipping a `.git` directory without `HEAD`; no `git` call, so an invalid nested repo that `git` would ignore still counts, as it does for Codex), and only a real `.git` directory yields a root, so linked worktrees, submodules, `--separate-git-dir` checkouts and symlinked `.git`/`HEAD` fail closed (Codex's worktree validation is #1413). The native signal (`config/read`) decides; only the fallback is custom. `turn/start.sandboxPolicy` may avoid the trust write (P-C, not run) |
| Unknown `permission_mode` runs read-only | custom (policy) | 0.170.0, 2026-11-18 (DEC-5) | No native notion of Untether's mode names. Fail closed (exec keeps its old fail-open; an app-server-only tier on exec is refused before spawn) |
| Tier names and labels (Full auto, Safe, Ask me, Ask before writes, Auto-review) | custom (labels) | 0.171.0, 2026-11-23 (#421, DEC-5) | Codex has no named presets on app-server (the TUI's are client-side). Each tier is only a native (`approvalPolicy`, `sandbox`, `approvalsReviewer`) triple; `untrusted` is retired in the docs and `granular` is experimental, so neither is offered |
| Preamble | custom (prompt prefix) | 0.170.0, 2026-11-18 (DEC-15, PLAN Q2) | Native `thread/start.developerInstructions` exists, so this fails "no instructions prepended when a system-prompt option exists". The MVP keeps the bridge's prefix, as for every engine, because moving one engine needs a bridge seam; owed as a follow-up |
| Moderated answers | native passthrough | 0.170.0, 2026-11-18 (E2, PLAN Q6) | `agentMessage.moderation` is untyped (its `display` shape changed in one release); the text is shown as sent and `codex.app_server.moderated` logged once per run |
| Rows for items exec never emits | custom (rendering) | 0.170.0, 2026-11-19 | `collabAgentToolCall` (sub-agent row), `imageView`, and one generic row per unknown item type (logged once). Untether's own progress surface, fed from native items |
| Approval cards | native + rendering | 0.171.0, 2026-11-23 (#963) | The three stable approval requests, `serverRequest/resolved` and Codex's own decisions; the card text and buttons are Untether's surface. Plan mode questions are buttons (#965, rows below); MCP elicitation (#1243) is still declined with one ⚠️ row |
| `availableDecisions` read from an experimental field | native by exception (read-only) | 0.171.0, 2026-11-23 (findings H2, P-A) | The schema marks it experimental, yet the server sends it on stable connections (only `additionalPermissions` is stripped). Untether reads it as a hint and never asks for experimental fields |
| Decision-list fallback | custom | 0.171.0, 2026-11-23 (#963) | The stable schema has no decision list; when `availableDecisions` is absent Untether mirrors Codex's own `default_available_decisions` (approvals.rs L379) so the buttons match what Codex would offer |
| Deny always offered (`decline`) | custom (policy) | 0.171.0, 2026-11-23 (D2, P-A) | Codex's plain-command default set has no `decline`; it is in the decision enum, and P-A shows Codex accepts it unlisted and carries on. Stop (`cancel`) shows where Codex lists it |
| Permission grants limited to what the card shows | custom (policy) | 0.171.0, 2026-11-23 (#963) | Codex takes a granted subset (`GrantedPermissionProfile`); Untether grants only the network flag, paths, entries and glob depth it rendered, and names the rest as not granted |
| Unattended read-only hint ([#1525](https://github.com/littlebearapps/untether/issues/1525)) | custom (UX) | 0.174.0, 2026-12-09 | A cron or webhook run on Safe or Ask before writes gets approval `never` and a `read-only` sandbox, so its writes fail with no request to deny and the 🔒 footer never fired. Codex has no signal for "a write failed in the sandbox", so both transports mark `usage["unattended"]["read_only"]` and the bridge shows `🔒 unattended (…) · read-only (…)` plus the 💡 remedy (`permission_mode = "auto"` on the cron) once per trigger per process (`_UNATTENDED_HINTED`) |
| Unattended decline fallback | custom | 0.171.0, 2026-11-23 (#963, D4) | Cron and webhook runs send `never`, so none is expected; one that arrives is declined fail closed with the #835 🔒 row, log and footer, as for Claude |
| Auto-review rows | native + rendering | 0.171.0, 2026-11-23 (#963) | `item/autoApprovalReview/*` are stable methods with an `[UNSTABLE]` payload, read as dicts (a missing key gives a generic row). Overriding a denial (`thread/approveGuardianDeniedAction`) is #1245 |
| `/usage` quota and plan limits ([#966](https://github.com/littlebearapps/untether/issues/966), was the [#1370](https://github.com/littlebearapps/untether/issues/1370) gap) | native read, custom spawn | 0.171.0, 2026-11-23 (DEC-11) | `account/read` + `account/rateLimits/read` (stable) give plan, every bucket and window, `ordinaryUsageAllowed`, credits and the reset-credit count. Untether's `/usage` and exec runs have no Codex process to ask, so `runners/codex_reads.py` spawns `codex app-server` for one batch of reads (zero tokens, never `thread/start`; empty temp cwd; app-server allow-list of `extra_args`; pre-spawn guard). Both transports. Reset credits are shown as a count and never consumed (DEC-29) |
| Read caches | custom | 0.171.0, 2026-11-23 | Usage 60 s (failures 30 s), catalogue 1 h per cwd (failures 5 min), one lock per key. `/usage` must not spawn per tap and a final must never wait on a spawn. Keys hold the codex command and CLI version; values keep the auth kind and plan only, never email, user or account ids |
| Quota footer | native push (app-server) + custom cache peek (exec) | 0.171.0, 2026-11-23 | App-server merges `account/rateLimits/updated` (sparse; null never clears) into the cache. `codex exec --json` has no rate-limit event and no process after the run, so the exec footer only peeks the cache (≤ 15 min) filled by `/usage`, app-server pushes and the warm-up. Never spawns |
| Background warm-up | custom | 0.171.0, 2026-11-23 (DEC-27) | On the first Codex run per Untether process and cwd, then at most hourly, the catalogue and usage are read in the background once the run's process has spawned (never awaited). Within that hour, a run whose cwd has no fresh catalogue (it was read earlier, e.g. by an app-server run or the Reasoning page, and expired first) re-reads the catalogue alone ([#1478](https://github.com/littlebearapps/untether/issues/1478)). Without it an exec chat that never opened `/usage` or `/config` has no footer model or quota |
| Cost in dollars | native field, null on Pro | 0.171.0, 2026-11-23 (DEC-10) | `account/usage/read {threadId}.threadUsage` is `null` on a ChatGPT Pro login (three threads probed), so Untether shows no USD for Codex. Revisit if a plan reports it |
| Reasoning levels per model ([#846](https://github.com/littlebearapps/untether/issues/846)) | native: `model/list` + `config/read` (stable) | 0.171.0, 2026-11-23 | The Reasoning page lists the effective model's `supportedReasoningEfforts` with Codex's descriptions and default (`config.model_reasoning_effort` if the model lists it, else `defaultReasoningEffort`). The run-time drop of a level the model lacks is custom: Codex doesn't validate (unknown strings pass verbatim, `ultra` is clamped), and `drop_unsupported_reasoning` is pure, so it only peeks the cached catalogue (vocabulary when nothing is cached) |
| `ultra` | native level | 0.171.0, 2026-11-23 (DEC-26, probe T2) | Offered only where `model/list` lists it. T2: `-c model_reasoning_effort=ultra` (exec) and `turn/start.effort = "ultra"` (app-server) both accepted and ran (≈ 28k input tokens each, mostly cached, on a trivial prompt); no sub-agent started (`multiAgentMode: "explicitRequestOnly"` on the thread), so the sub-agent cost is still unmeasured. The page adds Untether's one note: Codex may start sub-agents |
| `persistent` ([#1664](https://github.com/littlebearapps/untether/issues/1664)) | native level | 0.177.3, 2026-12-12 | Listed after `ultra` by GPT-6.3 Astra only ("Keep working on long-running tasks"; the binary's persistent-mode instructions tell the model to keep improving after a first good result, for hours if needed). 0.177.3 hides it on Bedrock and Vertex AI, so it is offered only where `model/list` lists it. Probed: `-c model_reasoning_effort=persistent` (exec) and `turn/start.effort = "persistent"` (app-server; `ReasoningEffort` is a free string the model must advertise) both completed a trivial turn. The page adds Untether's note that a run can go on for hours |
| Footer model on exec ([#1360](https://github.com/littlebearapps/untether/issues/1360)) | custom (cached read or none) | 0.171.0, 2026-11-23 | `exec --json` never names the model (`thread.started` has only `thread_id`). The footer shows the chat's override, else the model Codex's own `config/read` resolves to for the run's cwd (else `model/list`'s `isDefault`), from the cache; a supplementary `started` event carries it when the warm-up lands mid-run. Unknown, or a `--profile` the read can't apply: no model shown, never a guess. App-server uses the `thread/start` echo and `model/rerouted` |
| Subagent tools ([#1695](https://github.com/littlebearapps/untether/issues/1695)) | native: `agents.enabled` config key; nothing for Untether to build | 0.179.0, 2026-12-21 | 0.179.0 adds exec-only `--subagents` / `--no-subagents`, which set `agents.enabled` for a new local thread (default on; an enabled `features.multi_agent_v2` wins). Children never get more than the parent turn: upstream `agent/child_config.rs` copies the turn's approval policy, approvals reviewer, permission profile (sandbox) and cwd onto the child after any role layer. Not a #209 bypass, but codex rejects both before `exec` (where `extra_args` sit) and on `exec resume` ("require a fresh local exec prompt"), so `extra_args` refuses them with a hint to set `agents.enabled` in `~/.codex/config.toml`. App-server: no new subagent methods or items on 0.179.0 (only a `ThreadTurnAgentActivity` record inside `thread/turns/list` metadata); sub-agent rows still come from `collabAgentToolCall` and `subAgentActivity` |
| Web search ([#423](https://github.com/littlebearapps/untether/issues/423)) | native: `web_search` config key | 0.171.0, 2026-11-23 (DEC-25) | Per-chat Codex default / Live / Off: exec `-c web_search="live"\|"disabled"` before `exec`; app-server `config.web_search` on `thread/start` and `thread/resume` (validated by Codex). `modelProvider/capabilities/read.webSearch` hides the setting; `configRequirements/read.allowedWebSearchModes` limits it. A resumed thread may keep its search provider (upstream #62144). `--ephemeral`, `--ignore-user-config`, `--ignore-rules` stay won't-do (DEC-12, re-verified on 0.171.0) |
| Model after `/model clear` on a resumed thread ([#1369](https://github.com/littlebearapps/untether/issues/1369)) | native: `config/read` + `thread/resume.model` (stable) | 0.170.0, 2026-11-22 | Probed: a thread started on `gpt-nonexistent` (its one turn failed `modelNotFound`, no tokens) resumed on `gpt-nonexistent` with no `model` and on the configured `gpt-6.1-sol` when `thread/resume` carried `config/read`'s `config.model`. With no model in Codex's config the thread keeps its saved model (`shortcut:`; `model/list`'s `isDefault` would cover it), so the `modelNotFound` hint also names `/new` |
| Model after `/model clear` on a resumed exec run ([#1747](https://github.com/littlebearapps/untether/issues/1747)) | native: root `--model` before `exec resume` | 0.179.0, 2026-12-24 | `exec resume` restores the thread's saved model and reasoning level unless the request overrides the model, provider or level (upstream `merge_persisted_resume_metadata`; openai/codex#66960, 0.178.0). With no chat override, a resumed run (also `--last`) passes the configured model from the cached `config/read` (else `isDefault`), which also brings back the configured reasoning level, and the footer names it. When nothing is cached, or it is over an hour old, or `~/.codex/config.toml` or a `.codex/config.toml` in the folder or above it has been edited, added or removed since, the run first waits for that read (`ensure_effective_model`, at most 4 s; about 1 to 1.6 s in practice). If the read fails or takes longer (`codex.reads.resume_timeout`), or with `--profile` or `--model` in `extra_args`, nothing is passed, the thread keeps its model and the footer names none |
| `% ctx`, compaction row | native | 0.170.0, 2026-11-19 (P8) | `thread/tokenUsage/updated` and the `contextCompaction` item (#832); no rollout-file reading (DEC-13) |
| Session compaction count | native (app-server); exec: none | 0.171.0, 2026-11-26 | the `contextCompaction` completion, counted by the bridge ([#1182](https://github.com/littlebearapps/untether/issues/1182)); exec has no compaction event, so no count |
| Steer into a running turn ([#964](https://github.com/littlebearapps/untether/issues/964)) | native `turn/steer` (stable), custom fallback | 0.171.0, 2026-11-26 (964-0 P-S1, P6) | Codex takes the text into the running turn (no new `turn/started`) and echoes it as a `userMessage` whose `clientId` is the `clientUserMessageId` Untether sent; that echo is the `↪️ steer received` row. Codex's refusals (no active turn, id mismatch, compact or review turn, output schema) fall back to Untether's queue. Custom: a steer sent but never answered (timeout, the turn ended first, the process exited) is reported steered and never queued again; if Codex never ran it, the run-end sweep says so. App-server only. With live sessions a steer to an idle session becomes a follow-up `turn/start` (no ack), like Claude |
| Turn state machine for live sessions ([#964](https://github.com/littlebearapps/untether/issues/964) phase 964-3a) | native `turn/start` / `turn/started` / `turn/completed` / `turn/interrupt` (stable), custom attribution | 0.171.0, 2026-11-26 (P-S1, P9) | Codex has no stable field linking a follow-up's `turn/start` to the `turn/started` it causes before the answer (P9 saw `turn/started` first), and on a busy thread `turn/start` steers instead (`start_or_steer_turn`). So Untether writes one follow-up at a time (registered before the write) and attributes the next `turn/started` to it only once its line is written; an earlier one is Codex's own, an answer naming a turn already running for another owner is an absorption, and an answer naming another turn than the attributed one re-labels it. A late answer to a start whose waiter was dropped is ignored. A sent but unanswered start is never written twice. `/cancel` interrupts the open turn by its id (waiting for a just-written follow-up's turn); an earlier turn's late `turn/completed` is ignored; approval cards belong to the turn they arrived in. The thread stays owned until the process has exited: stdin closed, then the exit grace, SIGTERM, a bounded wait, SIGKILL and a bounded reap; if the exit still can't be confirmed the thread stays owned (`codex.app_server.thread_kept`) |
| Live sessions never quarantine ([#964](https://github.com/littlebearapps/untether/issues/964) phase 964-3b) | custom (policy) | 0.171.0, 2026-11-27 (SRC thread processor) | Codex rollouts are durable, an interrupted turn too ("even an interrupted turn is durable now"), so a closed or dead live session is always resumable: every `closed` / `died` notice reports `quarantined: False`, and Claude's #631 quarantine is never used for Codex |
| Handoff wait before a resume ([#964](https://github.com/littlebearapps/untether/issues/964) phase 964-3b) | custom (known edge) | 0.171.0, 2026-11-27 | The bridge's #633 wait now applies to Codex: a resume waits until no process owns the thread (`_RUNS_BY_THREAD`, released only once the process has exited). It only waits after a close the process hasn't finished yet (e.g. an options change); on a timeout the message starts a fresh thread with the existing ⚠️ notice, and a process whose exit can't be confirmed (`thread_kept`) keeps its thread owned, so the resume goes fresh. Rare; logged as `session.handoff` |
| Trust re-checked before each live follow-up ([#964](https://github.com/littlebearapps/untether/issues/964) §16 item 6) | native `config/read` (stable), custom comparison | 0.171.0, 2026-11-27 | A live thread keeps the sandbox its spawn decided for up to 4 h, and Codex has no event for a trust or config change. For writable tiers Untether re-reads `config/read` before every follow-up or idle steer and compares the selected `[projects]` entry's `trust_level` (the #1408 lookup, repo root re-resolved), `sandbox_mode` and `model` with the spawn's. Any change, or no readable answer, closes the session (`trust_changed`, fail closed) and the message resumes through a fresh spawn that decides again. Read-only tiers never decided, so they aren't re-read. One stdout reader serves the run, and it is parked while the bridge delivers a final (up to two 60 s bounds), so a follow-up or idle steer waits for it to read again (`READER_HOLD_S`, 125 s; an idle steer goes to the queue as `result_pending`) before it writes, or its answer would go unread and fail closed as `unverifiable` ([#1447](https://github.com/littlebearapps/untether/issues/1447)) |
| Follow-up whose turn never starts ([#964](https://github.com/littlebearapps/untether/issues/964) phase 964-3b) | custom (bound) | 0.171.0, 2026-11-27 | No native signal says a written `turn/start` will never open a turn (answer lost, or answered and no `turn/started`). After 120 s (`FOLLOWUP_TURN_TIMEOUT_S`, Claude's injected-turn bound) it stops counting as pending (`codex.live_session.followup_turn_timeout`), so the session can take the next follow-up and close when idle; a turn that starts later anyway is Codex's own (`unknown`) |
| `sleep` item (`clock.sleep`) | native item + rendering | 0.171.0, 2026-11-26 (964-0) | The model waiting on a running command or on the user; it carries `durationMs`. Shown as `⏳ sleeping …`; its deadline feeds the stall monitor's expected-wait check (`live_wakeups`), so a long sleep isn't reported as a stall |
| Waiting flags for the stall watchdogs ([#1412](https://github.com/littlebearapps/untether/issues/1412) item 1) | native `thread/status/changed` (stable) | 0.171.0, 2026-11-26 (probe 1412-1) | `active{activeFlags: [waitingOnApproval]}` arrives just before an approval request and `active[]` once it is answered; any thread's flags (sub-agents too) make `awaiting_user_approval()` true, so a long approval is an expected wait, not a stall. The card fallback stays. On a stable connection `request_user_input` isn't offered, so `waitingOnUserInput` wasn't seen (the model asked in text and waited in a `sleep` item). `systemError` gives one ⚠️ row |
| `/compact` on app-server ([#964](https://github.com/littlebearapps/untether/issues/964)) | native `thread/compact/start` (stable), custom interception | 0.171.0, 2026-11-26 (964-0 P-C) | Codex's `/compact` is a TUI command, so over app-server the text would reach the model; Untether intercepts a bare `/compact` (with text it's a prompt) and sends the native request on the resumed thread. No session: refused before spawn. The final names no token figures: a resume with `excludeTurns: true` replays no `thread/tokenUsage/updated` (probed; without it one arrives), and the compact turn's own `last` is the compaction request, not the context left. Exec is unchanged (text) |
| Plan card ([#965](https://github.com/littlebearapps/untether/issues/965)) | custom (no native request) | 0.171.0, 2026-11-28 | Codex sends no plan-approval request; the TUI's "Implement this plan?" is client-side. Untether's card reuses Antigravity's store and callback (D4). The approved prompt "Implement the plan." is the TUI's and `thread/prepareApprovedPlan`'s text; the approved run is Ask me (D2) |
| plan-auto ([#965](https://github.com/littlebearapps/untether/issues/965)) | custom (sugar) | 0.171.0, 2026-11-28 | Untether approves its own card, as Claude's plan-auto does (#741); the plan is still posted. Opt-in per chat |
| Default-mode reset ([#965](https://github.com/littlebearapps/untether/issues/965), D1) | custom | 0.171.0, 2026-11-28 (P7) | Codex saves `collaborationMode` on the thread and has no stable way to clear it, so `/planmode off` alone would keep planning. An in-memory marker (`_PLAN_THREADS`) makes the next non-plan run open one experimental connection and send `mode: "default"` |
| Lost plan marker ⚠️ row ([#965](https://github.com/littlebearapps/untether/issues/965)) | custom (fallback) | 0.171.0, 2026-11-28 (P7) | The marker is lost on restart, `/continue` or a thread planned in the TUI. The stable resume echo (`ThreadResumeResponse.collaborationMode`) shows it, but only an experimental connection can switch, and respawning mid-run would need a second spawn. That one turn plans (chat's tier, no file changes), the row says to resend, and the next run resets |
| Folder of a resumed exec run ([#1866](https://github.com/littlebearapps/untether/issues/1866)) | native: exec-level `--cd` before `resume` | 0.179.0, 2026-12-27; accepted by 0.169.0 and 0.157.1 too | `exec resume` restores the thread's saved folder. Untether passes the run's own, as `thread/resume` does on app-server. The thread keeps its saved sandbox in the new folder: see the next row |
| Resumed exec run in a folder Codex doesn't trust ([#1866](https://github.com/littlebearapps/untether/issues/1866)) | native flag (exec-level `--sandbox read-only`), custom policy: Nathan, 2026-12-27 | 0.179.0, 2026-12-27 (isolated `CODEX_HOME`) | A thread started in a trusted project stays `workspace-write` in an unlisted one, where a fresh run is `read-only`. So before a resume (also `--last`) `codex_reads.folder_problem` reads `config/read` for the run's folder, links resolved, the same path as in `--cd`. What the user set decides first: `--sandbox`, `-c sandbox_mode` or `--profile` in `extra_args`, or `sandbox_mode` in the config that applies (a profile beats the user's file, not a trusted project's). A writable one passes nothing, a read-only one passes `read-only` with its own row (0.179.0 applies it on resume by itself too). Otherwise it passes `read-only` unless the entry Codex selects has `trust_level = "trusted"`. A read that fails or takes over 4 s is tried once more (about 8 s in all); if that fails too, and with a codex-cli that can't answer (before 0.169.0), the session is read-only as well, and the ⚠️ row says that the check failed, why, and that `/new` resets it. Never a writable sandbox. The flag sticks: the thread stays read-only in every folder, said once per folder (`_UNTRUSTED_THREADS`, in memory). About 0.4 s, before every message of a session that may write; skipped in Safe, and for a thread made read-only while its folder and the config files are the same (`_RESTRICTED_THREADS`). A folder marked `untrusted` is writable in a fresh exec run (0.179.0) but read-only on resume, as on app-server ([#1581](https://github.com/littlebearapps/untether/issues/1581)). **Limit:** a session started in a trusted project whose own `.codex/config.toml` sets `sandbox_mode = "danger-full-access"` keeps that full access when it moves to another trusted project; use `/new` there for a session with that project's own access. A linked worktree takes its main checkout's trust as Codex does (`linked_worktree_root`, checks from `trust.rs`); app-server still fails closed there ([#1413](https://github.com/littlebearapps/untether/issues/1413)) |
| Read-only exec runs never ask | native config key (`-c approval_policy="never"` after `exec`) | 0.180.0, 0.179.0, 0.177.1, 2026-12-30 (loopback model, isolated `CODEX_HOME`) | Since 0.174.0 exec no longer forces `never`, and a session keeps the approval policy and reviewer it was started with (since 0.180.0 `auto_review` by default in eligible writable ones). In the read-only sandbox that reviewer could grant a command that asks to leave it. So every `--sandbox read-only` run (Safe, and a resume in a folder Codex doesn't trust) passes the policy too. It beats `extra_args` and a profile, and stays with the thread like the sandbox does. Full auto is left to Codex. |
| Full auto resume names the sandbox ([#965](https://github.com/littlebearapps/untether/issues/965), [#1521](https://github.com/littlebearapps/untether/issues/1521)) | custom | 0.171.0, 2026-11-28 (dev-bot run); 0.174.0, 2026-12-09 | An omitted `sandbox` on `thread/resume` keeps the thread's saved one (a plan, Safe or Ask before writes turn's `read-only`), so every Full auto resume in a listed project sends Codex's own default (`config/read` `sandbox_mode`, else `workspace-write` for a trusted project, `read-only` otherwise); a fresh `thread/start` still omits it. Exec can't do this (`codex exec resume` takes no `--sandbox`, and Nathan chose not to send one before `resume`, except `read-only` in a folder Codex doesn't trust, [#1866](https://github.com/littlebearapps/untether/issues/1866)): a Full auto run resuming a thread Safe last ran gets a ⚠️ row saying to use `/new` (`_READ_ONLY_THREADS`, in memory) |
| Plan appended to the final ([#1522](https://github.com/littlebearapps/untether/issues/1522)) | custom | 0.174.0, 2026-12-09 | Codex sends the plan as its own `plan` item; any `agentMessage` ("Here is my plan.") would otherwise win the final, so a plan turn appends the plan text unless the chosen message already contains it. Item order isn't tracked, so text written after the plan shows above it |
| Preamble skipped on plan turns ([#965](https://github.com/littlebearapps/untether/issues/965)) | custom | 0.171.0, 2026-11-28 | Codex's Plan template governs the output, and the preamble's summary format fights its `<proposed_plan>` block (`preamble.skipped reason=codex_plan_mode`). Other turns keep the preamble (Preamble row above) |
| Plan checklist row ([#965](https://github.com/littlebearapps/untether/issues/965)) | native, opportunistic | 0.171.0, 2026-11-28 (P7) | `turn/plan/updated` (stable) depends on the model calling `update_plan`; P7 saw none on `gpt-6.1-sol`. A row only when it arrives |
| Question buttons ([#965](https://github.com/littlebearapps/untether/issues/965)) | native + rendering | 0.171.0, 2026-11-28 (P7) | `item/tool/requestUserInput` is a stable method with an "EXPERIMENTAL" payload, read leniently (null `options`, at most 3 questions and 4 options); the shared ask keyboard is Untether's surface |
| Async question card ([#1688](https://github.com/littlebearapps/untether/issues/1688)) | native + rendering | 0.179.0, 2026-12-21 | `request_user_input_async` arrives as the stable `agentMessage.delivery`/`questions` fields; the answer is a plain next user message, as the tool's contract says (Codex has no answer request for it). The option buttons and their store (reusing the plan card's) are Untether's surface. Not built: buttons for several questions or free-text questions (typed reply). No native opt-out exists that keeps the blocking tool (openai/codex#43821) |
| Answer to an async question while the turn runs ([#1850](https://github.com/littlebearapps/untether/issues/1850)) | native `turn/steer`, shared ask keyboard | 0.179.0, 2026-12-27 (schema, tool text) | No reply channel exists that beats a steer: `AsyncUserInputQuestion` is `{title, options}` with no id to answer to, no server request comes, and the only client methods for a running turn are `turn/steer` and `turn/interrupt`. `expectedTurnId` makes Codex refuse an answer for another turn. Codex doesn't say whether it waits, so every question is shown at once. Not covered: `send_message_to_user_async`, its sibling tool for a plain message, which still shows only with the final |
| `isSecret` never echoed ([#965](https://github.com/littlebearapps/untether/issues/965), D5) | custom (policy) | 0.171.0, 2026-11-28 | Codex flags the question, but the answer passes through Telegram and Untether. Untether never repeats, logs or shows it and drops it once sent; the user's own message isn't deleted |
| Empty answers for unattended runs and Ask mode off ([#965](https://github.com/littlebearapps/untether/issues/965)) | native fallback | 0.171.0, 2026-11-28 | `{answers: {}}` is a valid `ToolRequestUserInputResponse`, and Codex's Plan template has the model carry on with its best judgement when a question comes back unanswered. Not for the async tool, which takes no such answer: see the next row. It replaces the old `-32601` refusal |
| No waiting on an async question nobody can answer ([#1882](https://github.com/littlebearapps/untether/issues/1882)) | native `turn/steer` (app-server), native `sleep_tool` feature flag (exec); custom text | 0.180.0, 2026-12-28 | Codex has no setting that turns off `request_user_input_async` alone. A `model_catalog_json` without the tool would have to be rebuilt for each Codex version and would replace the user's own, and the model still slept with it. `sleep_tool=false` alone left an app-server turn open on 0.179.0; on exec the turn mostly ends |
| Ending an exec run that only waits for an answer ([#1933](https://github.com/littlebearapps/untether/issues/1933)) | custom | 0.180.0, 2026-12-29 (probes, `strings`, #43821) | Still no native opt-out for the async tool. A `PreToolUse` hook can deny it, but Codex silently skips a hook the user hasn't trusted, and Untether never bypasses hook trust. `developer_instructions` would replace the user's own. Exec takes no request, so a signal is the only way to end the turn. `RUST_LOG=codex_core::stream_events_utils=info` prints `ToolCall: <name>` on stderr, on resume too (seen 2026-12-29), but not when a call ends, and the format is undocumented: not used. Retire when openai/codex#43821 ships |
