# Integration Testing

Structured, repeatable integration test process run against `@untether_dev_bot` before every release. Tests exercise all 5 supported engines across the full feature surface.

> **Deprecated engines are out of the matrix.** `gemini` and `amp` are deprecated
> and no longer supported (they may be removed in a future release). Both are currently non-functional on the
> dev host — Gemini rejects individual accounts (upstream EOL 2026-06-18) and AMP
> returns `426` for out-of-date clients — so they **cannot** pass U1 and are no
> longer required at any release tier. Their chats and test projects stay in
> place for opt-in spot checks only. See
> [`runner-development.md`](https://github.com/littlebearapps/untether/blob/master/.claude/rules/runner-development.md) →
> "Deprecated engines — sweep exemption".

## Infrastructure

| | Details |
|---|---|
| **Dev service** | `untether-dev.service` → `@untether_dev_bot` |
| **Test projects** | `test-projects/test-{claude,codex,opencode,pi,antigravity}/` (plus deprecated `test-{gemini,amp}/`) |
| **Test chats** | 7 dedicated Telegram groups in the `ut-dev` folder, one per engine (2 deprecated) |
| **Engines** | Claude, Codex, OpenCode, Pi, Antigravity (⚠️ Gemini, Amp — deprecated, opt-in only) |

Antigravity (`agy`, [#558](https://github.com/littlebearapps/untether/issues/558)) joins the matrix with 0.36.1rc1. Of the five fleet hosts only lba-1 has `agy` installed, and its test project and test chat are set up as part of the 0.36.1rc1 run (see "0.36.1rc1 scenarios / results" at the end of this file).

## Automated Testing via Telegram MCP

All integration test tiers are fully automated by Claude Code using Telegram MCP tools and the Bash tool. The relevant MCP tools are:

- `send_message` — send test prompts and commands to engine chats
- `get_history` / `get_messages` — read back bot responses and verify expected behaviour
- `list_inline_buttons` — inspect inline keyboards (approval buttons, `/config` menus, `/browse`)
- `press_inline_button` — interact with inline keyboards (approve/deny, toggle settings)
- `reply_to_message` — reply to resume lines for session continuation tests (U4)

### Test chats

Tests are sent to the 5 supported engine chats (plus 2 opt-in chats for the deprecated, unsupported Gemini and AMP engines) via `@untether_dev_bot` (bot ID `8678330610`).
For DM-only tests (commands, `/at`, `/cancel`), use Nathan's personal DM chat ID with the bot — **not** the bot ID itself. The bot ID identifies the bot account; private chats are addressed by the user's chat ID. Resolve via the Telegram MCP `resolve_username` or by inspecting incoming `update.message.from.id` in the dev logs.

| Chat | Chat ID | Bot API chat_id |
|------|---------|-----------------|
| Claude Code | `5284581592` | `-5284581592` |
| Codex CLI | `4929463515` | `-4929463515` |
| OpenCode | `5200822877` | `-5200822877` |
| Pi | `5156256333` | `-5156256333` |
| Antigravity CLI | `5540298446` | `-5540298446` |
| Gemini CLI | `5207762142` | `-5207762142` |
| AMP CLI | `5230875989` | `-5230875989` |

> **Note:** The Telegram MCP (Telethon) accepts both positive and negative chat IDs.
> If a positive ID fails with `GEN-ERR-582` (PeerUser lookup), use the negative Bot API form.
> The negative-form retry in `resolve_entity()` started as a local patch (2026-04-14) and is now upstream:
> lba-1 runs telegram-mcp v3.2.8 with no local patch.

### Workflow

1. Claude Code sends a test prompt via `send_message` to the appropriate engine chat
2. Waits for the bot to process (sleep or poll via `get_history`)
3. Reads back the response via `get_history`/`get_messages` and verifies expected content
4. For interactive tests: uses `list_inline_buttons` and `press_inline_button` to interact with approval/config buttons
5. For resume tests: uses `reply_to_message` to reply to the resume line

### Additional MCP tools for media tests

- `send_voice` — send an OGG/Opus voice file as a voice message (for T1)
- `send_file` — send a file with optional caption (for T2, T3, T5)

`send_file` / `send_voice` only accept paths under the MCP's workspace root, so stage upload files under a gitignored path in the repo (e.g. `test-projects/.r15-src/`) and delete them afterwards.

### Log inspection and issue creation

After running integration tests, Claude Code MUST:

1. **Check dev bot logs** via Bash tool: `journalctl --user -u untether-dev --since "1 hour ago" | grep -iE "\[warning|\[error|traceback"`
2. **Check for zombies/FD leaks**: `ps aux | grep defunct`, FD count via `/proc/<pid>/fd`
3. **Track test results**: for each test, note pass/fail/error with reason. Distinguish between Untether bugs and upstream engine API errors (e.g. authentication failures, rate limits, engine-side crashes)
4. **Create GitHub issues** via GitHub MCP for any Untether bugs discovered during testing — engine API errors are not Untether bugs unless Untether handles them poorly (crashes, hangs, no error message)

### Tests with special tooling

These tests were previously considered "manual" but can be automated via MCP and Bash:

- **T1 (voice message)** — use `send_voice` with a pre-recorded OGG/Opus test file
- **T5 (media group)** — use `send_file` to send multiple files rapidly (may not trigger media group coalescing depending on Telegram API batching)
- **B4 (SIGTERM drain)** — use Bash tool: `kill -TERM $(systemctl --user show -p MainPID --value untether-dev)` (never `pgrep -f '.venv/bin/untether'` or `pidof untether`: the demo, dev-hf and dev-ws instances run the same binary, and `pidof` also matches staging)
- **B5 (log inspection)** — use Bash tool: `journalctl --user -u untether-dev --since "1 hour ago"`

## Engine Feature Matrix

| Capability | Claude | Codex | OpenCode | Pi | Antigravity | Gemini ⚠️ | Amp ⚠️ |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **Support status** | Yes | Yes | Yes | Yes | Yes | Deprecated | Deprecated |
| Interactive approval | Yes | Yes (app-server) | - | - | Yes (Ask me, agy plugin) | Flag only | - |
| Plan mode | Yes | Yes (app-server) | - | - | Yes (Plan first) | - | - |
| Ask questions | Yes | Yes (app-server, plan mode) | - | - | Yes (agy plugin) | - | - |
| Resume/continue | Yes | Yes | Yes | Yes | Yes | Yes | Yes |
| Model override | Yes | Yes | Yes | Yes | Yes | Yes | Yes |
| Reasoning levels | Yes | Yes | Yes (`--variant`) | Yes (`--thinking`) | Yes (per model) | - | - |
| API cost tracking | Yes | - | Yes | - | - (tokens only) | Yes | Yes |
| Subscription usage | Yes | Plan quota (`/usage`, #966) | - | - | Quota groups (`/usage`) | - | - |
| Diff preview | Yes | Yes (app-server) | - | - | Yes (Ask me, agy plugin) | - | - |
| Steer follow-ups | Yes | Yes (app-server) | - | - | Yes (agy plugin) | - | - |
| Live sessions | Yes | Yes (app-server) | - | - | Opt-in (`[antigravity] live_sessions`; Workspace and Full access) | - | - |

Antigravity has four permission modes. Two are picked before the run and were all 0.36.1rc1 had: **Workspace** (the
default: `agy`'s own `--mode=accept-edits` under Untether's no-shell agent, so file edits inside the project and no
shell) and **Full access** (explicit). From 0.36.1rc4 **Plan first** runs too (agy's `--mode=plan`; the plan is answered with Approve / Deny / Let's discuss,
[#981](https://github.com/littlebearapps/untether/issues/981)), and **Ask me** asks in Telegram before shell, web, MCP
and files outside the project, once Untether's agy plugin is installed
([#980](https://github.com/littlebearapps/untether/issues/980); AG-49 to AG-58; trusting agy config Untether doesn't manage: AG-61 to AG-61h, [#1032](https://github.com/littlebearapps/untether/issues/1032)). Question buttons and steer need the
same plugin (AG-27 to AG-34). A blocked tool shows as a `⚠️ Blocked: …` progress row.

---

## Test Tiers

### Tier 1: Universal Tests (all 5 supported engines)

Run in every supported engine's dedicated chat. Validates the core event pipeline.
The deprecated `gemini` and `amp` chats are excluded — they cannot pass U1 and are
not required at any tier.

In the Antigravity chat the rows run in the default **Workspace** mode, which edits files inside the project and
blocks shell commands. U7's read of a missing file needs no shell. U6 needs a prompt that runs long without a shell
command (for example a 1500-word essay), because Workspace blocks shell loops.

> **Antigravity in Workspace (0.36.1rc1):** Workspace runs use Untether's no-shell agent ([#1037](https://github.com/littlebearapps/untether/issues/1037)), so `agy`
> answers with its file tools. **U4:** `agy` has no rename or delete file tool in this mode, so it copies the file to
> the new name and leaves the original; that is the expected result. A conversation keeps the agent it started
> with: after switching a chat between Workspace and Full access, send `/new` before the next row. **U2:** Workspace
> on agy 1.5 and later has no folder-list tool, so expect one read action; that is by design.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| U1 | **Basic prompt** | `create a file called hello.txt with "hello world"` | Progress messages appear, final answer renders, footer shows model name, resume line present | #62 (missing model), #65 (footer repeat), stream threading (#98) |
| U2 | **Multi-tool prompt** | `list the files in this directory, then read the README if one exists` | Multiple action phases show in progress, tool names visible in verbose mode | Event counting, action tracking |
| U3 | **Long response** | `write a detailed explanation of how TCP/IP works, at least 2000 words` | Message splits correctly across multiple Telegram messages, no truncation, footer only on last chunk | #65 (footer repeat), #59 (entity overflow), message splitting |
| U4 | **Resume session** | After U1 completes, reply to the resume line: `now rename hello.txt to greetings.txt` | Resume token works, session continues, new progress + final answer | Resume token parsing per engine |
| U5 | **Model override** | `/model set <name>` (the `/config` → Engine & model page points there; only an OpenCode chat also has a picker, **Choose model**, [#512](https://github.com/littlebearapps/untether/issues/512)), then send a prompt; `/model clear` afterwards | Footer shows overridden model name | #77 (AMP model flag), build_args correctness |
| U6 | **Cancel mid-run** | Send a long prompt (not a bare `sleep N` — Claude Code may block a standalone foreground sleep (`Blocked: standalone sleep 90` seen on rc18); use e.g. a `for i in $(seq 1 90); do sleep 1; done` loop), then `/cancel` before it finishes | Run stops, completion message appears, no orphan process | Graceful cancellation, process cleanup |
| U7 | **Error handling** | Send a prompt that will fail (e.g. `read /nonexistent/file/path`) | Error renders in Telegram, no crash, session ends cleanly | Stderr sanitisation (#85), error formatting |
| U8 | **/usage** | `/usage` after a completed run | Claude: subscription info; Codex: plan quota ([#966](https://github.com/littlebearapps/untether/issues/966)), then last-session token totals; OpenCode: last-session token totals (`📊 <engine> · last session in this chat`, #417); Pi: the same header and session line, then `No token counts were reported for this session.` (Pi's usage shape isn't read yet, [#899](https://github.com/littlebearapps/untether/issues/899)); Antigravity: per-group quota + last-session tokens | #89 (429 handling), cost tracking |
| U9 | **/export** | `/export` after a completed run | A reply with an attached `untether-export-<engine>-<sid>-<stamp>.md` document captioned `📄 Session export — <engine> · N events · Markdown` / `Session: <id>` (`/export json` attaches a `.json`). The file has the session header, a `**Usage:**` line whose scope depends on the engine: `$X (session total) · N turns · Ys (last run)` for Claude (#1266: Claude's cost is a running session total); `… · last run` for OpenCode (cost / turns / duration / tokens all from the latest run); `N in / M out tokens · thread total` for Codex (tokens only, a running thread total); `<duration> (last run) · N in / M out tokens (thread total)` for Antigravity (#1158); no `**Usage:**` line for Pi, whose usage shape isn't read yet ([#899](https://github.com/littlebearapps/untether/issues/899)). Then every action and the full, untruncated answers; it doesn't include the user prompts. Log: `command.attachment_sent command=export` | #63 (missing usage in export), #418 (file attachment), #1158 (per-engine usage scope), #1266 (Claude session-total cost) |
| U10 | **/browse** | `/browse` | File browser appears with inline keyboard, can navigate directories | Browse command, path traversal safety |

### Tier 2: Claude-Specific Tests (interactive features)

Run in the Claude test chat only. C1, C2, C5 and C6 need `/planmode off` (Accept edits); C3 needs `/planmode on`. Since #749, plan mode never raises a Bash or Edit button, so C1 cannot pass with plan mode on ([#747](https://github.com/littlebearapps/untether/issues/747)).

> **Dev-config precondition (rc15 run).** `~/.untether-dev/untether.toml` has `[engines.claude] allowed_tools = ["Bash", "Read"]`, so **Bash never raises an approval button** on the dev bot (`claude.allowed_tools.prompting_mode_override`, #749), and `~/.claude/settings.json` allows `WebFetch(domain:example.com)`. Approval recipes therefore use **Write to a path outside the project** (acceptEdits auto-accepts writes inside it), e.g. `/tmp/it-<run>-a.txt`. The dev bot's Claude session no longer has a WebFetch tool (it offers firecrawl or a subagent instead), so WebFetch recipes don't raise a card any more; use the out-of-project Write instead ([#1509](https://github.com/littlebearapps/untether/issues/1509)). This applies to C1, C2, C6, R15-5a, R15-6a, R15-7d and R15-8k.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| C1 | **Tool approval** | `/planmode off`, then `use the Write tool to create /tmp/c1-probe containing x` (outside the project) | Approve/Deny/Discuss buttons appear, clicking Approve proceeds, tool executes | #104 (buttons not appearing), #103 (progress stuck) |
| C2 | **Tool denial** | `write the word hi to /tmp/it-<run>-c2.txt` (outside the project), click Deny | Denial message reaches Claude, Claude acknowledges and continues | #66 (deny retry loop) |
| C3 | **Plan mode outline** | Send a complex prompt, click "Pause & Outline Plan" | Claude writes outline, then Approve/Deny/Let's discuss buttons appear automatically | Outline flow (#87; the cooldown was retired in [#570](https://github.com/littlebearapps/untether/issues/570)), post-outline approval |
| C4 | **Ask question** | Send a prompt that triggers AskUserQuestion (e.g. `should I use TypeScript or JavaScript for this?`) | Question appears with option buttons, user reply routes back to Claude | AskUserQuestion flow |
| C5 | **Diff preview** | `/planmode off`, `/config` → Diff preview → on, then `create /tmp/c5.txt containing hello` (outside the project; R15-8n confirmed this recipe in the rc15 run) | The Write approval shows a fenced diff block: `📝 /tmp/c5.txt` then `+ hello`; for an Edit, removed lines start `- ` and added lines `+ ` (before the rc15 fix added lines rendered as `- ` list items) | Diff preview rendering |
| C6 | **Rapid approve/deny** | Two `Write`s outside the project (`/tmp/it-<run>-c6a.txt`, `/tmp/it-<run>-c6b.txt`): approve the first, quickly deny the second | No spinner hang, no stale buttons, clean state transitions | Early callback answering, button cleanup |
| C7 | **Subscription usage** | `/usage` with subscription footer enabled | Shows 5h/weekly format | Subscription footer rendering |

### Tier 3: Telegram Transport Tests

Tests specific to how Untether uses Telegram — message formatting, media, input types. Run in any engine chat unless noted.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| T1 | **Voice message** | Record and send a voice note as prompt | Transcription appears, prompt runs, response renders | Voice transcription pipeline, codec handling |
| T2 | **File upload** | Send a file with caption `/file put src/test.txt` | File appears in project directory, confirmation message | File transfer, path safety, size limits |
| T3 | **File download** | `/file get CLAUDE.md` (every test project has one; not all have a README) | File downloads to Telegram chat | File serving, MIME types |
| T4 | **Forward coalescing** | Send a prompt and forward 3 messages within `forward_coalesce_s` (1 s) — forwards on their own, with no prompt, are ignored by design (`forward.message.ignored`, DEBUG) | Messages combined into single prompt, one run starts (not three) | `forward_coalesce_s` debounce, metadata annotation |
| T5 | **Media group** | Send 3+ images/files at once (shift-click to batch) | Bundled as single upload batch, not 3 separate runs. **Note:** MCP `send_file` sends individual documents, not Telegram albums — true media group coalescing requires the Telegram client's batch-send. MCP tests verify file handling and no-crash behaviour. | `media_group_debounce_s`, auto-put mode |
| T6 | **Emoji in response** | `respond with 5 different emoji flags and bold the country names` | Entities render correctly, no offset corruption | UTF-16 entity offsets (emoji = 2 code units, not 1 Python codepoint) |
| T7 | **Code block splitting** | `write a 200-line Python script` | Code blocks split cleanly across messages, syntax highlighting preserved | Entity boundary splitting, pre/code nesting rules |
| T8 | **Stale button click** | Wait for a session to complete + clean up, then click an old Approve button | Toast "Expired" or similar, no crash, no spinner hang. Not exercisable with the Telegram MCP tools: keyboards are removed with the progress message when the run ends, so no stale button remains (a vacuous PASS) | Stale callback_data, cleaned-up session registry |
| T9 | **Directive routing** | `/codex list the files here` (in Claude chat) | Codex runs instead of Claude, correct project context | Directive parsing, engine override |
| T10 | **Branch directive** | In a chat bound to a project that is **its own git repo** with at least one commit (not `test-projects/test-claude`: it isn't a repo, so git finds the Untether checkout around it and `@develop` would add a `develop` branch and worktree to the Untether repo). E.g. `git init` a scratch project, commit one file, add it as a dev-config project, then `/claude @develop create hello.txt` | The run's cwd is `<project>/.worktrees/develop` on branch `develop` (created from the default branch when missing); `hello.txt` lands there, not in the project root. Remove the worktree and branch afterwards | Branch directive, context resolution |
| T11 | **Markdown table** ([#797](https://github.com/littlebearapps/untether/issues/797)) | `Reply with a 3-row, 3-column markdown table comparing tea, coffee and water (columns: drink, caffeine, notes), with inline code in one cell, then one sentence after it` | Each row on its own line; header row bold; no `|---|` separator line; inline code still renders as code; the sentence after the table is on its own line | commonmark has no table rule — rows used to collapse into one run-on line of pipes |

### Tier 4: Configuration and Overrides

Tests for per-chat and per-topic settings that affect run behaviour. Use forum topics if available.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| O1 | **Engine override** | `/agent set opencode`, then send a plain prompt (no directive) | OpenCode runs, footer shows OpenCode model | Per-chat engine default, override hierarchy |
| O2 | **Reasoning level** | `/config` → Reasoning → pick a level (e.g. Low), then send a prompt (Claude, Codex, OpenCode and Pi; Antigravity's page is **Effort**, with the levels its current model accepts) | Reasoning model used, footer reflects it | Reasoning flag in build_args |
| O3 | **Listen mode** | `/listen mentions` in group, send plain text, then `@bot do something` | Plain text ignored, @mention triggers run | Listen mode filtering (renamed from `/trigger` in v0.35.3 [#297](https://github.com/littlebearapps/untether/issues/297); deprecated alias still works) |
| O4 | **Ask mode toggle** | `/config` → ❓ Ask mode → off, send prompt that would trigger AskUserQuestion | Question auto-denied instead of shown | Ask mode auto-deny path |
| O5 | **Context set** | `/ctx set test-claude main`, send prompt | Run uses test-claude project on main branch | Context resolution, project switching |
| O6 | **Context clear** | `/ctx clear`, send prompt | Falls back to chat/project default | Context fallback chain |
| O7 | **Chat session mode** | Set `session_mode = "chat"` in config (the dev config already has it), restart dev bot, send prompt 1, then prompt 2 (no reply) | Prompt 2 continues same session without needing resume reply | Stateful session mode |
| O8 | **Override persistence** | Set `/agent set pi`, restart dev bot, send prompt | Pi still runs — override survived restart | State file persistence |
| O9 | **Override clear** | `/agent clear`, send prompt | Falls back to project/global default engine | Override cleanup |

### Tier 5: Cost, Budget, and Operational

Tests for cost tracking, budget enforcement, and operational commands.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| B1 | **Budget Stop at limit** | Set `[cost_budget] enabled = true`, `max_cost_per_day = 0.01`, `auto_cancel = true` (hot-reloads), send two prompts; tap **Run anyway**. Then `max_cost_per_run = 0.01` and a prompt that starts a background task | 2nd prompt refused with `🛑 Daily budget reached …` + **Run anyway**, which runs it once; per-run: first reply carries `🛑 Stopped: run cost …` and the session closes with no wake turn | Daily gate, Run anyway, turn-boundary stop (#896) |
| B2 | **Daily budget warning** | Set `[cost_budget] enabled = true`, `max_cost_per_day = 0.05`, run several cheap prompts | Warning appears when approaching threshold | Daily accumulation, warn_at_pct |
| B3 | **/stats** | Run several prompts across engines, then `/stats` | Per-engine run counts, action counts, durations render | Stats aggregation |
| B4 | **SIGTERM drain** | Start a run, then `kill -TERM $(systemctl --user show -p MainPID --value untether-dev)` from shell | Active run drains, completion message sent, bot exits cleanly | Signal handling, graceful shutdown |
| B5 | **Log inspection** | After running several tests, check structured logs | No unhandled exceptions, no FD leak warnings, no zombie processes | Operational health |

### Tier 6: Stress and Edge Cases

Harder to trigger but catches the most production bugs.

| # | Test | What to send | What to verify | Catches |
|---|------|-------------|----------------|---------|
| S1 | **Stall detection** | Send a prompt likely to take >5 minutes, or `kill -STOP` the engine process. For MCP tool threshold: send a prompt that triggers a slow MCP tool (e.g. Cloudflare observability query) | Stall warning appears in Telegram after threshold; MCP tool stalls show "MCP tool running: {server}" instead of "session may be stuck"; `/proc` diagnostics available | #95 (stall not detected), #97 (no diagnostics), #99 (stall loops), #105 (stall during tools), #154 (MCP tool threshold) |
| S2 | **Concurrent sessions** | Send prompts in two different engine chats simultaneously | Both run independently, no cross-contamination, both complete | Session isolation |
| S3 | **Bot restart mid-run** | Start a run, then `/restart` | Active run drains gracefully, bot restarts, can start new runs. **By design** ([#559](https://github.com/littlebearapps/untether/issues/559), [#690](https://github.com/littlebearapps/untether/issues/690)): a `/restart` sent in the chat of the only active run is treated as a self-restart and gets only the 10 s drain (`shutdown.drain.self_restart evidence=origin_match`), so a run that needs longer is killed, not drained. To see a full drain, send `/restart` from a different chat than the running one | Graceful restart, drain logic |
| S4 | **Verbose mode** | `/verbose` on, then send a prompt | Progress shows tool details (file paths, commands, patterns) | Verbose rendering |
| S5 | **Config persistence** | Toggle settings via `/config`, restart dev bot, verify settings stick | Settings survive restart | State file persistence |
| S6 | **Empty/whitespace prompt** | Send an empty forward (Telegram clients and Telethon refuse to send a whitespace-only text message, so that variant can't be exercised) | Bot handles gracefully, no crash | Input validation |
| S7 | **Rapid-fire prompts** | Send 5 short numbered messages (`rapid 1` … `rapid 5`) in quick succession to the same chat | No text is lost: every message is either merged into a run's prompt (all merged texts reach the agent, in order) or answered/queued on its own. No double-spawn, no crash. Ask the agent to echo the numbers it received, and check `forward.prompt.merged` (`merged_count`) / `forward.prompt.flushed` in the logs | Race condition, session locking, forward-coalesce merge ([#794](https://github.com/littlebearapps/untether/issues/794)) |
| S8 | **Very long prompt** | Paste 4000+ characters as a single message | Prompt reaches engine intact, no truncation | Telegram message limits, prompt forwarding |
| S9 | **Concurrent button clicks** | Two rapid clicks on the same Approve button | Only one approval processed, second gets toast, no double-execute | Callback deduplication |
| S10 | **`/cancel` while a run is starting** | Any engine, best in a group chat with a saved session. Send a short prompt, then `/cancel` as its own message (not a reply) about 1.5 s later: after the 1 s `forward_coalesce_s` window, while the card still reads `queued` | A `cancelled · <engine> · Ns` card, with the resume line kept, and nothing written over it; **no** `nothing running in this chat.` reply. Since [#1716](https://github.com/littlebearapps/untether/issues/1716) a run with a `queued` card starts its engine at once (`runner.start` under 1 s after `preamble.applied`), so the cancel stops a running engine: `cancel.requested`, then `handle.cancelled`. Only a run with no `queued` card (a fresh session, a cron) can still log `handle.cancelled_before_start`, with **no** `runner.start` for that prompt. Variants: a `/cancel` inside the 1 s window gives only `🗑️ Dropped 1 message sent just before /cancel — send it again if you still need it.` (`forward.prompt.dropped reason=cancel`), with no card and no "nothing running"; one that lands while the `queued` card is still being sent (send the prompt right after another bot message, so group pacing holds the card) turns that card into the same 🗑️ notice (`prompt.dropped_in_line command=cancel`, no `runner.start`, [#1727](https://github.com/littlebearapps/untether/issues/1727)); one that lands after `runner.start` gives the ordinary U6 cancelled card. If every try lands on a variant, record the start-up case as NOT EXERCISED, not a pass (a fresh session can reach `runner.start` in under a second, and sending through Telegram MCP adds about 2 s before the bot sees a message) | `/cancel` during start-up answered "nothing running" and the run went ahead ([#1082](https://github.com/littlebearapps/untether/issues/1082), [#1105](https://github.com/littlebearapps/untether/issues/1105)) |

> **S7 and [#794](https://github.com/littlebearapps/untether/issues/794) (fixed in 0.35.5rc13):** prompts sent inside the `forward_coalesce_s` window (default 1 s) are now **merged** into one run instead of replacing each other. Messages sent further apart than the window run (or queue) separately, so a 5-message burst may produce one run or a few — either is fine. The pass bar is **no lost text**: for each of the 5 messages, confirm its number reached the agent (in a merged prompt, its own run, or a visible queue note). A message whose text appears in no run is a **FAIL**. `journalctl --user -u untether-dev -o cat | grep -E "forward.prompt.(merged|flushed)"` shows each merge (`merged_count`, `merged_message_ids`) and each early flush (`reason`).

### Tier 7: Command Smoke Tests (quick, any engine)

Run quickly to verify all commands respond.

| # | Command | Expected | Time |
|---|---------|----------|------|
| Q1 | `/ping` | Pong + uptime | 1s |
| Q2 | `/config` | Settings menu with buttons | 1s |
| Q3 | `/usage` | Usage info or "no session" | 1s |
| Q4 | `/export` | Export file (📎 `.md` + caption) or "no session" | 1s |
| Q5 | `/browse` | File browser | 1s |
| Q6 | `/verbose` | Toggle confirmation | 1s |
| Q7 | `/cancel` | "Nothing running" or cancels | 1s |
| Q8 | `/planmode show` (Claude chat) | Current permission mode, unchanged (bare `/planmode` toggles the mode, so a smoke test must not send it) | 1s |
| Q9 | `/stats` | Session statistics or empty | 1s |
| Q10 | `/ctx` | Current context or "none set" | 1s |
| Q11 | `/agent` | Current engine override or default | 1s |
| Q12 | `/listen` | Current listen mode | 1s |
| Q13 | `/file` | Usage help or file browser | 1s |
| Q14 | `/at 60s smoke test` | "⏳ Scheduled" confirmation; run fires after ~60s | 70s |
| Q15 | `/at 5m test` then `/cancel` | Scheduling confirmation; cancel drops pending; no run after 5m | 10s (skip 5m wait) |
| Q16 | `/ping` in a chat a cron targets. The dev config has no crons: add a far-future `[[triggers.crons]]` with that chat's `chat_id` (e.g. `schedule = "0 3 1 1 *"`) and remove it afterwards. Crons hot-reload, but `[triggers] enabled` must already be on (turning it on needs a dev restart) | Pong + a ⏰ line: `⏰ triggers: 1 cron (<id>, <schedule>)` for one trigger, or a count such as `⏰ triggers: 2 crons, 1 webhook` for more; both are a pass. With no cron for the chat there is no ⏰ line, which is not a fail | 1s |
| Q17 | `/auth codex` in a private chat with the dev bot, on a host where Codex is signed in. Send it **without** `confirm` and stop there: never start the device flow just to cancel it. Codex deletes `~/.codex/auth.json` as soon as the flow starts, which signs every instance on the host out until the flow ends ([#1655](https://github.com/littlebearapps/untether/issues/1655)) | `⚠️ Codex is already signed in on this host…` ending `Send /auth codex confirm to go ahead.`; no `codex login --device-auth` process starts and `codex login status` still says logged in | 2s |

### Codex app-server tier (CX, 0.36.2rc2+, [#962](https://github.com/littlebearapps/untether/issues/962))

Run when any changed-area row below names CX-*, and for every 0.36.2 rc. Chat: **Codex CLI** (`-4929463515`),
project `codex-test` → `test-projects/test-codex`. Setup: back up `~/.untether-dev/untether.toml`, add
`transport = "app-server"` under `[engines.codex]` (it hot-reloads with `watch_config = true`; if not, restart
`untether-dev` from a shell outside any dev-bot session). Logs:
`journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E 'codex\.(app_server|rpc|compaction)'`.
Restore the TOML afterwards. Every CX run also covers Tier 1 U1–U10 on Codex with **both** transports.

| # | Test | What to send / do | What to verify |
|---|---|---|---|
| CX-1 | **Transport on** | U1 | `runner.start` argv has `app-server --listen stdio://`; `codex.app_server.ready version=<installed>` once per binary; footer shows the real model (e.g. `gpt-6.1-sol`), resume line `` `codex resume <uuid>` ``; one `codex app-server` in `ps` during the run, none after |
| CX-2 | **Core rows** | U2, U3, U4 (resume), U7 | All pass with the same rows as exec; U4's spawn logs `resume=<id>` at INFO (`thread/resume` shows only at debug level, under `codex.rpc`); U7's error text is redacted and the saved session kept |
| CX-3 | **Cross-transport resume** | U1 on exec → switch to app-server → reply to the resume line; then back to exec and reply again | The same thread id continues both ways |
| CX-4 | **`% ctx`** ([#832](https://github.com/littlebearapps/untether/issues/832)) | U2 | The header shows `N% ctx` (no `~`), N = `last.totalTokens / modelContextWindow` of the last `thread/tokenUsage/updated` (debug log), half up; `runner.completed context_pct=N`. On exec, no `% ctx` |
| CX-5 | **Compaction row** (#832) | `extra_args = ["-c","notify=[]","-c","model_auto_compact_token_limit=28000"]`, then a prompt that reads about five files of 30 kB each and summarises them (Codex 0.179 shortens long command output, so two or three files stay under the limit; don't lower the limit to 20000, which sits just above the base context and compacts after every step) | A `🗜️ Compacting context…` row becomes `🗜️ Context compacted`; `codex.compaction.completed count=1`; `runner.completed compactions=1 compaction_trigger=auto` (N, not 1, if the prompt crosses the limit more than once); the run completes. Restore `extra_args` |
| CX-6 | **Cancel mid-command** | U6 (`for i in $(seq 1 60); do echo $i; sleep 1; done`), `/cancel` at about 10 s | `codex.app_server.interrupt ok=true`; the command row closes as cancelled; no `sleep` child left (`ps`); the process exits within 5 s |
| CX-7 | **Typed error** | `/model set gpt-nonexistent`, send a prompt, then `/model clear` | The model-not-found hint (from `usage.codex_error_info`), no retries, session kept |
| CX-8 | **Unattended cron** | A `run_once = true`, `* * * * *` cron on `codex-test` (as R1/R4); wait ≤ 60 s | `codex.app_server.permissions` shows `approvalPolicy: never` requested and effective; the run finishes without waiting; any server request is declined with a ⚠️ row. Remove the cron |
| CX-9 | **Safe on app-server** | `/config` → Approval policy → safe; R15-CS2 prompt | `thread/start` sends `sandbox: "read-only"` and the echo is `readOnly`; the `touch` fails inside Codex's sandbox |
| CX-10 | **Flag guard** | `extra_args` with `--skip-git-repo-check` on app-server; then `--trust` on exec | Both refused at load with the flag named (`--skip-git-repo-check` as "managed by Untether", `codex.config.invalid`); nothing spawned. Restore `extra_args` |
| CX-11 | **Ask me: approve** | Ask me in a trusted `codex-test`; `run curl -sI https://example.com` | Card "Permission Request [codex] - Run command" (or "Network access to `example.com`") showing the exact command, with Approve / Deny / Stop (+ Always allow if offered); push arrives; Approve → command runs; the card is retired and a separate "✅ Approved permission request" reply is posted; push deleted |
| CX-12 | **Deny vs Stop** | Same, tap ❌ Deny; repeat, tap 🛑 Stop | Deny: `approval.answered decision=decline`, item `declined`, Codex carries on. Stop: `decision=cancel`, turn `interrupted`, final "🛑 Stopped: tell Codex what to do differently…"; next message resumes |
| CX-13 | **Always allow** | Ask before writes; `run curl -sI https://example.com` (back up `~/.codex/rules/` first; `git status` runs in the read-only sandbox without asking); tap 📌 Always allow (saved on this host); repeat the same command with the same URL (Codex 0.179 offers the full command, URL included, as the rule, so another URL asks again) | Second run doesn't prompt; `~/.codex/rules/default.rules` gained the rule (`["curl", "-sI", "https://example.com"]`); restore |
| CX-14 | **Diff preview** | Ask before writes, Diff preview on; `create notes.txt containing hello` (ask Codex to use apply_patch) | Card shows a fenced `+ hello` diff; Approve → file exists. Diff preview off → card lists `notes.txt` without the diff |
| CX-15 | **Withdrawal** | Trigger a card, then `/cancel` | `turn/interrupt` logged; keyboard gone in the final render; a late tap says the session ended; no stray push; no row left running |
| CX-16 | **Auto-review** | Auto-review; make an empty folder `~/cx16-dir`, then `delete the folder ~/cx16-dir` (outside the project; not in `/tmp`, which is inside Codex's writable sandbox and needs no review) | 🛡️ "Auto-review: …" then allowed / denied with the rationale; no buttons, no push |
| CX-17 | **Unattended + Ask me** | `run_once` cron in an Ask me chat that needs network | `approvalPolicy: never` requested and echoed; no card; run finishes; any request gives one 🔒 row + footer line |
| CX-18 | **Originator + push** | Group chat, `approval_originator_only = true`; a second account taps | Refused before the early answer; the originator's tap works; push deleted after the answer |
| CX-19 | **`/usage`** | `/usage` | Plan line, `7d` bar with % and reset matching the Codex TUI `/status`; credits and reset count; "no quota spent" line; last-session block; log `codex.reads.usage` with `elapsed_ms` < 3000; no `thread/start` in the debug log |
| CX-19a | **`/usage` cached** | `/usage` twice within 60 s | One `codex app-server` spawn in the log |
| CX-19b | **Logged out (exec, dev instance only)** | point `untether-dev` at an empty `CODEX_HOME` via the dev unit's env, `/usage`, restore | "isn't signed in" line; no traceback |
| CX-19c | **Footer** | `/config` → Cost & usage → subscription footer on; U1 | Footer `⚡ 7d: N%`; app-server log shows `account/rateLimits/updated` merged; exec footer appears once `/usage` or the warm-up has run |
| CX-20 | **Reasoning catalogue** | `/config` → Reasoning with no chat model | Model `gpt-6.1-sol (from your Codex config)`; six buttons with Codex's descriptions; default `low` |
| CX-20a | **Model without `ultra`** | `/model set gpt-6-luna`, open Reasoning; then set Ultra on `gpt-6.1-sol` first and switch to luna, send U1 | Five buttons; saved `ultra` shown as ignored; run argv / `turn/start` has no effort; progress note names the ignored level |
| CX-20b | **Picked level reaches Codex** | Set High, U1 | exec argv `-c model_reasoning_effort=high`; app-server `turn/start.effort = "high"`; footer shows `high` |
| CX-20c | **Exec footer model (#1360, exec)** | `/model clear`, U1 straight after a restart | Footer model = `gpt-6.1-sol` (Codex config), never `codex-mini-latest`; log shows `codex.reads.catalogue` from the warm-up; if the read fails or a `--profile` is set, no model shown |
| CX-21 | **Web search Live** | `/config` → Web search → Live; R15-15a prompt | Web-search row; argv `-c web_search="live"` / `thread/start.config.web_search = "live"` |
| CX-21a | **Web search Off** | Off; same prompt | No native web-search row (`web_search: disabled` sent). Codex either says it can't search or answers through a connected ChatGPT app (e.g. a `codex_apps.*` tool call): Off stops only Codex's own search, so an app reaching the web is not a FAIL ([#1523](https://github.com/littlebearapps/untether/issues/1523)) |
| CX-21b | **Resume keeps setting** | reply to the CX-21 resume line with Off set | `thread/resume.config.web_search = "disabled"` in the log; note #62144 provider pinning if a search still happens |
| CX-21c | **`--remote` refused** | Add `extra_args = ["--remote", "ws://127.0.0.1:1"]` to the dev config | Reload fails naming `--remote` (not the value), the previous config stays in effect; remove it |
| CX-22 | **Live follow-up** ([#964](https://github.com/littlebearapps/untether/issues/964)) | U1, then a follow-up within 30 s | Same `codex app-server` PID; `codex.live_session.injected`; `turn_started reason=followup`; `turn/start` carries `clientUserMessageId`; the reply threads under the follow-up |
| CX-23 | **Steer** (#964) | Follow-up mode steer (or `/steer <text>`) while a turn runs `sleep 30` | `steer.written … mid_turn=True` and `codex.app_server.steer_accepted turn_id=…` (the running turn, sent as `expectedTurnId`), then `steer_delivered`; `↪️ Steered into the current run.`; `↪️ steer received` row; one final covering both |
| CX-24 | **Queue** (#964) | Follow-up mode queue; a second prompt while the first turn runs | The second prompt's `turn/start` only after `turn/completed`, on the same PID; two finals in order |
| CX-25 | **Steer fallback** (#964) | `/compact` on a thread with a session, then `/steer x` while it compacts | `codex.app_server.steer_refused reason='cannot steer a compact turn'`; "The current run is ending — queued instead."; x runs after the compaction |
| CX-26 | **`/compact`** (#964) | In a chat with a session (live or idle): bare `/compact`; then `/new` and `/compact` again | Idle (no live session): `preamble.skipped reason=native_command` and `codex.app_server.compact_started`; live: `codex.live_session.injected` then `runner.completed compaction_trigger=manual` (the injected request logs no `compact_started`); both: 🗜️ row, `session.compaction_counted count=N` once; `🗜️ Context compacted (manual)`; with no session "Nothing to compact…" (`compact_no_conversation`) and nothing spawned |
| CX-27 | **Idle close, `/cancel`, `/new`** (#964) | Wait past 60 s after an answer; then `/cancel` on an idle session; then `/new` on an idle session | Process gone each time: `codex.live_session.stdin_closed reason=idle_no_tasks`, then `reason=cancel` for both `/cancel` and `/new` (`/new` closes through the shared cancel path); `closed quarantined=False`; replies per #902/#895 |
| CX-28 | **Options change** (#964) | `/model set <other>` while a session is live, then a prompt | `codex.live_session.options_changed`; the old PID exits; the prompt resumes the same thread on a new PID with the new model |
| CX-29 | **Death notice** (#964) | `kill -TERM` the idle session's `codex app-server` PID | `codex.live_session.died_unexpectedly`; "⚠️ The Codex session ended unexpectedly"; the next message resumes the thread |
| CX-30 | **Restart drain + steer on exec** (#964) | B4 with a live Codex session; then `transport = "exec"` and `/steer x` while a run works | Clean drain (`shutdown.live_sessions_closed`); on exec "↪️ Codex steers on the app-server transport (transport = "app-server" under [engines.codex]) — queued instead." (`steer.fallback reason=engine`) |
| CX-31 | **Plan turn** ([#965](https://github.com/littlebearapps/untether/issues/965)) | `/planmode on`; `Plan a script that prints today's date` | `codex.app_server.initialized experimental=True`; `codex.app_server.thread_settings mode=plan`; `preamble.skipped reason=codex_plan_mode`; the final is the plan text; footer `plan first`; then the card "📋 Codex's plan is ready — <title>" with ✅ Approve Plan / ❌ Deny / 💬 Keep planning (`codex.plan.card auto=False`) |
| CX-32 | **Approve** (#965) | Tap ✅ on CX-31's card | `antigravity.plan.decision decision=approve engine=codex`; a new run on the same thread: `turn/start` input "Implement the plan.", `codex.app_server.plan_mode_reset`, `thread_settings mode=default`, footer `ask me`, effective sandbox `workspace-write` (trusted project); the final starts "📋 Plan (approved) — <title>"; the next plain message is a plan turn again |
| CX-33 | **Deny / Keep planning / supersede** (#965) | A new plan, tap ❌; another plan, tap 💬 and reply `make it UTC` | ❌: `decision=deny`, nothing runs; 💬: `decision=discuss`, the card stays; the reply's plan posts a new card and the old one loses its buttons (`review_card.retired`, #1074) |
| CX-34 | **plan-auto** (#965) | `/planmode plan-auto`; CX-31's prompt | Footer `plan first (auto)`; the card posts as "✅ Plan approved (auto)" with no buttons (`codex.plan.card auto=True`, `codex.plan.auto_approved`); the implement run starts with no tap (`codex.plan.auto_enqueued`) |
| CX-35 | **Question buttons** (#965, [#1688](https://github.com/littlebearapps/untether/issues/1688)) | `/planmode on`; `Before planning, ask me with request_user_input whether to use Python or Bash, then plan hello world`; tap an option; repeat and type an answer of your own instead | codex-cli 0.177 and later offer the async question tool in plan mode, so the run ends with the question in its final and a card follows: "❓ Codex asked — <question>", one button per option and "Tap an answer to send it to Codex, or reply in this chat in your own words." (`codex.app_server.async_question card=True`; no "Other (type reply)" button, no `codex.app_server.question`). A tap edits the card to "✅ Sent to Codex: <option>" (`antigravity.plan.decision decision=answer`) and the next turn's plan uses it. A typed reply works the same and the open card becomes "ℹ️ No longer current — Codex has moved on." (`review_card.retired`). Outside plan mode no question buttons appear. If Codex uses the older blocking tool instead (`codex.app_server.question`), the card has option buttons plus "Other (type reply)" and the row closes `❓ answered` |
| CX-36 | **Unattended plan** (#965, #1688) | `run_once` crons with `permission_mode = "plan"`: (a) `Plan a hello world script`; (b) CX-35's prompt | (a) The plan is the final, no card; 🔒 footer `denied plan approval` whose hint names `permission_mode = "auto"` (`permission.unattended_deny reason=plan_mode`). (b) Codex asks with the async tool: the question text is in the final, no card, and the run doesn't wait. There is no 🔒 question row on this path; `{answers: {}}` with the #835 🔒 row only comes with the older blocking tool. Remove the crons |
| CX-37 | **Leaving plan mode + exec** (#965) | After CX-31 (no approve): `/planmode off`, `create date.sh`; then `transport = "exec"` and `/planmode on` | `codex.app_server.plan_mode_reset`, effective sandbox `workspace-write`, `date.sh` created in the chat's tier; on exec `/planmode` replies "Plan mode needs the app-server transport", and a stored `plan` mode is refused before spawn (session kept). Restore the TOML |
| CX-38 | **Session approval** | Ask before writes; `create a.txt, then append to a.txt`; tap 🔁 Allow for session on the first | Second write doesn't prompt (same run) |
| CX-39 | **Sub-agent** | Ask before writes; `use a sub-agent to create child.txt` | Card says "(sub-agent)" and shows the diff; Approve → file exists |
| CX-40 | **Tier page + exec refusal** | `/config` → Approval policy on app-server (5 tiers), set Ask me; switch to `transport = "exec"`; send a prompt | Page shows 6 tiers (Plan first included, #965), then 2; home reads "ask me (needs app-server)"; exec run refused before spawn naming the fix; saved session kept; restore |
| CX-41 | **Untrusted project** | Record `sha256sum ~/.codex/config.toml`. Ask me, `Reply PONG`: (a) flat: a project with no `[projects]` entry; (b) nested ([#1408](https://github.com/littlebearapps/untether/issues/1408)): a git repo inside a listed folder, with no entry of its own; (c) shadowing: a subfolder whose own entry has no `trust_level`, inside a trusted repo; (d) control: a subfolder of the trusted `codex-test` | (a)–(c): log `codex.app_server.untrusted_read_only cwd=… repo_root=…`, `sandbox: read-only` sent, ⚠️ row; (d): `workspace-write`, no row; the sha is unchanged after all four and no new `[projects."…"]` key appears |
| CX-42 | **`/continue` with a warm session** ([#1733](https://github.com/littlebearapps/untether/issues/1733)) | app-server, live sessions on: `Remember COBALT, reply OK`; `/continue which word?` within 2 s of the answer; repeat after about 30 s idle, and once straight after `/cancel` on the warm session. Send it from a script or in the same tool block as the wait | COBALT each time, no "already has an active writer" card; `codex.live_session.continue_closed` (not after `/cancel`), then the old process gone (its `subprocess.exit` line can be up to about 0.5 s late), then the new `subprocess.spawn` |
| CX-43 | **Included usage used up, credits left** ([#1780](https://github.com/littlebearapps/untether/issues/1780)) | Only while the account's plan usage is used up (`ordinaryUsageAllowed` false in `codex.reads.usage allowed=False`): `/usage`, then U1 on either transport | With credits: `💳 Your plan's included usage is used up, so Codex is now using credits.`, the Credits line, and a `💳 Codex is using credits` footer; no 🛑. Without credits: the 🛑 lines and a refused turn |

CX-19…CX-21b run on both transports unless the row says otherwise. CX-22…CX-29 need app-server with `[watchdog] live_sessions` on (the default); re-run CX-6, CX-11 and CX-15 inside a follow-up turn when the live-session code changes. With CX-31…CX-37, re-run the Claude plan rows (ExitPlanMode card, plan-auto) and AG-41…AG-46 (shared plan-card store), CX-11 / CX-15 inside a plan turn, and CX-22 with a mode switch.

Untrusted project (P1): CX-1 in a project with no `[projects]` entry in `~/.codex/config.toml` and a writable
`sandbox_mode` shows the ⚠️ read-only row, and `~/.codex/config.toml` is unchanged afterwards (`cmp` against a
backup). Never add the trust entry for a test project.

---

## rc4 scenarios (v0.35.1rc4)

> Release-specific sections: rc4, rc7, B-LIVE and rc12–rc14 follow here; **rc15 and rc17 are at the end of this
> file**, after "Known Limitations and Gotchas" (rc16 shipped the rc15 run's fixes and added no section of its own).

Run these in addition to the standard tiers for rc4.

| # | Scenario | Expected |
|---|----------|----------|
| R1 | **Hot-reload cron add** | Edit `~/.untether-dev/untether.toml` to add a `* * * * *` cron; no restart; wait 60s | New cron fires at next minute; `triggers.manager.updated` log line present |
| R2 | **Hot-reload webhook add** | Add a new `[[triggers.webhooks]]` entry; curl the new path | Returns 202; run dispatched to the configured chat |
| R3 | **Hot-reload webhook secret change** | Change `secret` on existing webhook; curl with old secret | 401; new secret returns 202 |
| R4 | **`run_once` cron** | Add `run_once = true` cron with `* * * * *` | Fires once, skips next minute, `triggers.cron.run_once_completed` log line |
| R5 | **Trigger source in footer** | Trigger a cron run | Final message footer shows `⏰ cron:<id>` next to model |
| R6 | **Bridge voice hot-reload** | Toggle `voice_transcription = false` in TOML; send a voice note | Not transcribed; `config.reload.transport_config_hot_reloaded` log line with `keys=['voice_transcription']` |
| R7 | **Bridge allowed_user_ids hot-reload** | Add a new user id to `allowed_user_ids`; have that user send a message | Message routed on the next message (no restart) |
| R8 | **update_id persistence** | `systemctl --user restart untether-dev` mid-conversation | Startup log `startup.offset.resumed`; no duplicate processing of pre-restart messages |
| R9 | **sd_notify READY=1** | `systemctl --user status untether-dev` after start | "Active: active (running)" only appears after READY=1 |
| R10 | **sd_notify STOPPING=1 during drain** | `systemctl --user restart untether-dev` while a run is active | journalctl shows `sdnotify.stopping` before `shutdown.draining` |
| R11 | **One invalid trigger ([#1117](https://github.com/littlebearapps/untether/issues/1117))** | Add a second cron with an unknown key (`future_key = 1`) next to a valid `* * * * *` cron; save (hot-reload) | Valid cron still fires; Telegram notice `⚠️ Trigger config: 1 trigger skipped (invalid)` naming the bad id; ERROR `triggers.trigger_invalid phase=reload`; no `triggers.init_failed` |
| R12 | **Failed reload keeps old secret ([#1117](https://github.com/littlebearapps/untether/issues/1117))** | With a bearer webhook live, change its `secret` and set `[triggers.server] port = "x"` in the same save; curl with the old secret | Notice `⚠️ Trigger config reload failed: …` with `The old webhook secret is still active for: <id>`; old secret still returns 202; `config.reload.triggers_failed` logged; neither secret appears in `journalctl` |
| R13 | **Webhook never inherits bypass ([#1142](https://github.com/littlebearapps/untether/issues/1142))** | Make the dev Claude chat resolve to bypass: send `/planmode clear` there and set `[engines.claude] permission_mode = "bypassPermissions"` in `~/.untether-dev/untether.toml` (`/planmode` and `/config` have no bypass button; a chat-level bypass only exists hand-stored in `telegram_chat_prefs_state.json`, which gives `origin=chat`). Add a bearer `agent_run` webhook with `chat_id` = that chat, **no** `project`, `engine = "claude"`, `prompt_template = "Use the Write tool to create /tmp/r13-webhook.txt containing x"`, plus a mode-less `* * * * *` cron with `run_once = true` to the same chat; save (the audit re-runs on reload). curl the webhook | Startup/reload: WARN `trigger.cron.inherits_bypass origin=engine_config outcome=runs_with_bypass` and `trigger.webhook.no_project` (each once). Webhook run: `runner.start` args contain `--permission-mode default`, not `bypassPermissions`; WARN `claude.webhook_bypass_downgraded trigger=webhook:<id> origin=toml` once; the Write is denied (`permission.unattended_deny`, `🔒 unattended (webhook:<id>)` footer); `/tmp/r13-webhook.txt` absent. The cron run still spawns `--permission-mode bypassPermissions`. Restore the engine `permission_mode` and the chat's `/planmode`, and remove both triggers |
| R14 | **Exposed server + trusted proxy header ([#1119](https://github.com/littlebearapps/untether/issues/1119))** | With a bearer webhook live on the dev server (loopback bind) and `[triggers.server] rate_limit = 5` (a restart if you change it), save `exposed = true`, `trusted_proxy_header = "CF-Connecting-IP"` and a second webhook with `auth = "none"` (hot-reload). curl the `auth = "none"` path; then 7 POSTs to the bearer path with a wrong secret and `-H 'CF-Connecting-IP: 203.0.113.9'`, one with the right secret and the same header, and one with the right secret and `-H 'CF-Connecting-IP: 198.51.100.7'` | ERROR `triggers.server.refused_unauthenticated exposed=true webhook_ids=['<open id>']` and a Telegram notice `⚠️ Trigger config: 1 trigger skipped` naming `webhook <open id>: refused` ([#1146](https://github.com/littlebearapps/untether/issues/1146)); the open path returns `404`. Wrong secret: `401` ×5 then `429`; WARN `triggers.webhook.auth_failed remote=203.0.113.9` with `locked_out=true` on the 5th; the right secret from `203.0.113.9` gets `202` ([#1596](https://github.com/littlebearapps/untether/issues/1596); `429` before v0.36.3), from `198.51.100.7` gets `202`. Remove `exposed` / the header and the open webhook afterwards (saving the header without `exposed` logs WARN `triggers.server.trusted_proxy_header_ignored`) |

---

## rc7 scenarios (v0.35.4rc7 — no-op empty-resume recovery)

Bespoke scenario for the dangling-tool_use → empty-resume regression fixed in
[#634](https://github.com/littlebearapps/untether/issues/634) (see
`docs/plans/2026-07-16-noop-resume-remediation/`). Run in the Claude chat
(`5284581592`) — the failure mode is specific to Claude's background-subagent
lifecycle and the control channel (`.claude/rules/control-channel.md`).

### B-RESUME: background-subagent lingering resume recovery

| Step | Action | What to verify |
|---|---|---|
| 1 | Send a prompt that spawns a background subagent AND keeps the model busy, e.g. `Launch a background agent to summarise the README, then wait for it.` Don't send anything else — let the run sit so the process lingers past the result (post-result limbo, the dangling-tool_use shape). | Progress messages appear; a result phase completes but the process doesn't fully wind down immediately |
| 2 | Send a follow-up in the same chat: `what did it find?` — this resumes the session from step 1 | A follow-up run starts using the resume token from step 1 |
| 3 | **Assert** on the step-2 response | A REAL answer (`num_turns > 0`, non-empty result); the run footer's session id is EITHER a **different** id than step 1 (fresh recovery) OR the **same** id together with real work shown (healthy resume); NO "engine returned an empty result" notice appears anywhere in the response |
| 4 | **Negative control** — in a fresh exchange with no background agent involved, send a plain two-message conversation, e.g. `what's 2+2?` then reply to the resume line with `and 3+3?` | Both messages resume the SAME session id — a healthy resume must not trigger spurious quarantine or fresh-session diversion |
| 5 | **Log verification**: `journalctl --user -u untether-dev --since "10 minutes ago" \| grep -E "runner.empty_result\|session.auto_resend_fresh\|session.quarantined\|session.resume_diverted_fresh"` | If steps 1-3 hit the dangling/empty-resume path, every `runner.empty_result` line is followed by `session.auto_resend_fresh` (or the session already carries `session.quarantined` + `session.resume_diverted_fresh` from a prior hit) — never a bare `runner.empty_result` with no recovery event after it |

> **0.35.5rc11 (#776):** with live sessions a follow-up to a lingering session is normally *injected into it* (same session id, no resume), so steps 1–3 now expect the SAME session id and a real answer, with `claude.live_session.injected` in the log and no `runner.empty_result`. The quarantine/fresh path is only expected with `[watchdog] live_sessions = false`. The B-LIVE scenarios below cover the new behaviour directly.

### B-LIVE: live-session scenarios (0.35.5rc11+, #776)

Run in the Claude chat (`5284581592`). Prompts that background work should say *"end your turn immediately"* so the result lands before the work finishes. Log checks: `journalctl --user -u untether-dev -o cat | grep -E "claude.task|claude.turn|live_turn|live_session|resume_guard|cost.turn_delta"`.

| # | Scenario | Prompt shape | Pass criteria |
|---|---|---|---|
| B-LIVE-1 | Background Bash wake | start `sleep 40 && echo X` with `run_in_background`, end turn; reply "GOT: <output>" when notified | turn-1 final at result time; a **new** message `🔔 Background task finished — <desc>` with the output ~40 s later; `claude.turn.started reason=task_finished`; `cost.turn_delta` for both |
| B-LIVE-2 | Background Agent wake + follow-up while it runs | launch one background subagent (`sleep 45`, report), end turn; while it works send a quick question | the question is answered **immediately** under its own message (`steer.written` and `claude.turn.started reason=followup`); the agent's result arrives later with the 🔔 header (not "Claude continued") |
| B-LIVE-3 | Follow-up into a live session | start a 50 s background task, end turn; send a follow-up | exactly **one** `subprocess.spawn` for the exchange; follow-up answered within seconds; wake delivered afterwards; no `session.resume_diverted_fresh` / `auto_resend_fresh` |
| B-LIVE-4 | Restart with a live task | start a 600 s background task, end turn; `systemctl --user restart untether-dev` | restart completes in seconds (not the 120 s drain); `shutdown.live_sessions_closed count=1`; notice `⏳ Untether is restarting — stopping 1 background task: …`; rc=0, nothing quarantined |
| B-LIVE-5 | Monitor ticks | Monitor a 3-tick loop (10 s apart), end turn; reply "TICK n" per tick | since rc13 ([#785](https://github.com/littlebearapps/untether/issues/785)) each tick is folded into the background status message as a `↳ TICK n` line (`background_status.folded`, `live_turn.fold_decision decision=fold`), not a separate message; the stream end arrives as a 🔔 wake |
| B-LIVE-6 | `/cancel` idle session, then resume | start a 600 s background task, end turn; `/cancel`; then ask a question | `⏹ Stopped 1 background task: …`; `claude.live_session.stdin_closed reason=cancel`; the question resumes the same session and gets a real answer; `claude.resume_guard.absorbed`; no `runner.empty_result` |
| B-LIVE-7 | Approval inside a wake turn (plan mode) | start a 20 s background task, end turn; "when it finishes, create /tmp/x via ExitPlanMode" | the ExitPlanMode keyboard renders on the **wake turn's** progress message; Approve → file written; wake final delivered |

**Required tiers:** rc7 → Tier 7 (command smoke) + Tier 1 (Claude only) + B-RESUME. rc8 → add Tier 1 (all 4 supported engines, confirm no cross-engine regression from the quarantine store) + Tier 2 (interactive/plan).

Automate via Telegram MCP (`send_message`, `get_history`) + Bash (`journalctl --user -u untether-dev`) exactly as the other tiers. See `scripts/audit-noop-resume.sh` for the post-deploy fleet-wide correlation check (Layer 4 of the remediation plan) that runs the same five-event correlation across all hosts after rollout.

---

## rc12 scenarios (0.35.5rc12)

Run these in addition to the standard tiers and B-LIVE for rc12. Unless noted, use the Claude chat (`5284581592`). Log checks: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| RC12-1 | **Per-run stream binding ([#510](https://github.com/littlebearapps/untether/issues/510))** | Start a long Claude run in the Claude chat (e.g. `run sleep 90 in the foreground, then say DONE`). While it runs, send a short Claude prompt in a second chat (the Codex chat with a `/claude` directive, see T9). | Two `session.summary` lines with **different** `session_id`s; the short run's `event_count` / `duration_seconds` are its own (small), and the long run's summary, written after the short one finished, shows its own `event_count` and `last_event_type=result` — never the short run's values. The long run shows no stall warning or wake-up countdown borrowed from the other chat. |
| RC12-2 | **No false rate-limit notes ([#790](https://github.com/littlebearapps/untether/issues/790))** | Run U1-U4 and B-LIVE-1 in the Claude chat; also `uv run pytest tests/test_claude_cli_schema_drift.py` against the installed CLI. | No `⏳ Rate limited` note on healthy runs; no `claude.rate_limit_event` line with `retry_after_source=bare` or `default` unless a real `rejected` snapshot arrived. A `⚠️ 5h limit N% used — resets HH:MM` note appears at most once per window, and only if utilisation is ≥ 70%. Drift test passes (or skips when the CLI is absent). |
| RC12-3 | **API-retry note ([#792](https://github.com/littlebearapps/untether/issues/792))** | Opportunistic: only if a `claude.api_retry` line appears during the session (Anthropic 429/529/5xx). | The progress message shows one `🔁 API error <status> (<category>) — retrying in Ns (attempt n/m)` line that updates in place; no stall WARN during the back-off (`threshold_reason=api_retry_waiting`); `claude.api_retry` is INFO, WARN only on the final attempt. If no retry occurs, mark *not exercised*, not fail. |
| RC12-4 | **Live-idle hold is not a stall ([#787](https://github.com/littlebearapps/untether/issues/787))** | Set `[watchdog] subagent_timeout = 120` (the Claude CLI always has child processes — its MCP servers — so the threshold is `active_children` = `subagent_timeout`, 900 s by default, not 300 s), start a 200 s background sleep (`python3 -c "import time; time.sleep(200)"`, `run_in_background`), end the turn; wait for the 🔔 wake; restore the key. Without the override, the hold must exceed 900 s | No `progress_edits.stall_detected` and no stall message during the hold; one `progress_edits.stall_live_idle_suppressed` INFO; the run's `session.summary` has `stall_warnings=0`, `peak_live_idle_seconds` close to the hold, and a small `peak_idle_seconds`. |
| RC12-5 | **Close-grace overrun, no quarantine ([#791](https://github.com/littlebearapps/untether/issues/791))** | Passive: after any idle close, check `close_grace_expired`. Forced repro (optional): after a plain reply with no background work, find the Claude PID and `kill -STOP <pid>` so it can't honour stdin EOF; wait ~80 s (60 s idle + 15 s grace + 5 s); then send a follow-up. | Any `claude.live_session.close_grace_expired` WARN carries a proc snapshot (state, wchan, CPU, children) and `idle_clean=true` for an idle close; it is followed by SIGINT, then `claude.live_session.forced_teardown ... quarantined=false`. No `session.quarantined reason=forced_teardown_after_result` for that session; the follow-up resumes the **same** session id with no `session.resume_diverted_fresh`. A close over a live task (not idle) is still quarantined. |
| RC12-6 | **Wake-turn attribution, one push per finish ([#785](https://github.com/littlebearapps/untether/issues/785))** | Launch one background subagent that runs 2-3 tool calls and reports, end the turn. | Exactly **one** notifying `🔔 Background task finished — <task description>` message per finish (not `🔔 Claude continued`, and not a subagent's inner task name); any second turn for the same task arrives silently. Logs may show `claude.turn.retro_attributed`, `claude.turn.task_end_paired`, `live_turn.retro_attributed` or `claude.turn.notification_ignored`. |
| RC12-7 | **Queued note under a live session ([#781](https://github.com/littlebearapps/untether/issues/781))** | The chat in **Queue** follow-up mode (`/queue` with no text, or `/config` → ↪️ Follow-up → Queue; not Steer, which folds the follow-up into the session instead). Start a 60 s background task and let the turn end; as soon as its answer arrives, while the task is still running, send a follow-up as a separate message. Keep it more than `forward_coalesce_s` (1 s) after your previous message: two messages closer than that are merged into one prompt (`forward.prompt.merged`) and no note appears. | The session is idle between turns, so the follow-up's card shows no `⏳ Queued …` note ([#1154](https://github.com/littlebearapps/untether/issues/1154)) and is answered within seconds in the same session. The `⏳ Queued — sent as soon as Claude's current turn ends (background tasks keep running).` note (no `/cancel to drop it`) appears only when the follow-up waits behind an earlier follow-up that hasn't started yet. With `live_sessions = false` the old `⏳ Queued behind the previous run's N background task(s) …` wording returns. |
| RC12-8 | **`<br>` rendering ([#786](https://github.com/littlebearapps/untether/issues/786))** | `Reply with exactly: first line<br>second line, then a two-row markdown table with a <br> inside one cell, then the literal text <br> inside backticks` | The first `<br>` renders as a line break; the table cell shows a space, not `<br>`; the backticked `<br>` stays literal code; no other HTML tag is interpreted. |
| RC12-9 | **Filenames not auto-linked ([#788](https://github.com/littlebearapps/untether/issues/788))** | `Mention CLAUDE.md, scripts/healthcheck.sh:12, src/untether/runner.py and https://example.com/notes.md in plain text, no code formatting` | The three filenames render as inline code, not links (no `claude.md` domain link); the `https://` URL stays a clickable link. |
| RC12-10 | **Voice vocabulary ([#789](https://github.com/littlebearapps/untether/issues/789))** — *superseded by R15-11 (its "no prompt set" precondition wasn't true on the dev bot)* | `send_voice` a clip saying *"open CLAUDE dot MD and AGENTS dot MD and summarise them"* with no `voice_transcription_prompt` set in the dev config. | Transcript contains `CLAUDE.md` and `AGENTS.md` (not "Claw.md"); both render as inline code in the echoed transcript. Effect is model-dependent, so a near-miss is a soft fail: note it and don't block the release. |

**Required for rc12:** Tier 7 + Tier 1 (all 4 supported engines, because #510 changed the base `run_impl` spawn order) + B-LIVE-1…7 + RC12-1…9, RC12-10 if a voice clip is available.

---

## rc13 scenarios (0.35.5rc13)

Claude chat (`5284581592`) unless noted. Background prompts should use `python3 -c "import time; time.sleep(N)"` rather than a bare `sleep N`: the CLI blocks long foreground `sleep` calls inside subagents. Log checks: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| RC13-1 | **Background status ([#777](https://github.com/littlebearapps/untether/issues/777))** | `/planmode auto`; launch a background Agent (40 s Python sleep) plus two background Bash jobs (25 s, 75 s), reply "launched", end the turn; send `/ping` while they run | The progress message shows `⏳ background (N)` rows; after the answer, one **silent** status message replies to the prompt and is edited in place (`🤖 … · tok · tools`, `🐚 … · elapsed`); `/ping` shows `⏳ background: 3 tasks running`; the message finalises to `✅ all 3 background tasks done`. Logs: `background_status.opened` / `.finalised` |
| RC13-2 | **Wake-ack consolidation ([#785](https://github.com/littlebearapps/untether/issues/785))** | Same as RC13-1, asking for one short sentence per finish and a summary at the end | Short acks appear as `↳` lines in the status message (`live_turn.fold_decision decision=fold`); only the final summary arrives as a new **pushed** 🔔 message; no `🔔 Claude continued` no-op push after it |
| RC13-3 | **Wake reply anchor ([#795](https://github.com/littlebearapps/untether/issues/795))** | Launch background work from a follow-up that was injected into a live session | The 🔔 message and the status message reply to the follow-up that launched the task, not to the run's first prompt |
| RC13-4 | **Resumed / orphaned agent ([#801](https://github.com/littlebearapps/untether/issues/801))** | Background Agent prints `first`; on notify, SendMessage it back to run a 60 s Python sleep with `run_in_background=true`; reply with the output | `claude.task.revived`; the orphaned bash (`owned_by_subagent=True`) is listed in the status message and ends `status=completed` (never `killed`); `stdin_closed reason=idle_no_tasks` only after it; the output reaches the chat |
| RC13-5 | **Steer ([#775](https://github.com/littlebearapps/untether/issues/775))** | (a) run a 40 s foreground Python sleep, then `/steer also tell me the hostname`; (b) `/config` → ↪️ Follow-up → Steer, run `echo hi` + a 400-word story, send a plain message while the story streams; (c) with steer on, `/cancel` a run then send a question; (d) Codex chat: `/steer hi`; then `/queue` to reset | (a) `↪️ Steered into the current run.`, a `↪️ steer received` progress row, one final answering both (`claude.live_session.injected_absorbed`); (b) toast `Follow-up: steer`; a plain message sent while the story streams is steered into the run and answered in the same final (it only runs as its own turn when the session is idle); (c) `steer_window_closed reason=cancel`, `steer.fallback reason=no_live` and a normal resumed answer (a plain message gets no notice; only an explicit `/steer` replies `↪️ No live Claude run to steer — queued instead.`); (d) `↪️ Steer isn't supported on codex — queued instead.`; an idle live session gets no steer ack |
| RC13-6 | **Plan label ([#793](https://github.com/littlebearapps/untether/issues/793))** | `/planmode on`: plan A, tap ❌ Deny; in the same session plan B, tap ✅ Approve | The deny final has no `📋 Plan (approved):`; the approve final shows **plan B**; any `claude.plan.stale_input` line shows the file won |
| RC13-7 | **Turn complete + footer ([#798](https://github.com/littlebearapps/untether/issues/798), [#770](https://github.com/littlebearapps/untether/issues/770))** | Reply to a short prompt, then send a follow-up within 60 s; run U3 | The injected follow-up final ends `· ✓ turn complete`; on U3 only the last chunk has `💰`/`⚡`/`🏷`/`↩️` |
| RC13-8 | **Rapid prompts + tables ([#794](https://github.com/littlebearapps/untether/issues/794), [#797](https://github.com/littlebearapps/untether/issues/797))** | Send `rapid 1`, `rapid 2`, `rapid 3 — reply with the numbers` back to back; then `ALPHA` + `/codex … BETA` back to back; ask for a 3-row markdown table | One run answering 1, 2, 3 (`forward.prompt.merged merged_count=3`); ALPHA and BETA answered separately (`forward.prompt.flushed reason=directive`); every table row on its own line |
| RC13-9 | **Logs ([#799](https://github.com/littlebearapps/untether/issues/799), [#800](https://github.com/littlebearapps/untether/issues/800))** | After the above, count `claude.post_result_idle.tick` lines; grep for `Bearer [^[<]` and `eyJ[A-Za-z0-9_-]{10}` | Ticks appear only while an approval or question is pending; no credential shapes in the journal |

**Required for rc13:** Tier 7 + Tier 1 (all 4 supported engines) + Tier 2 (C1, C2, plan approve/deny) + B-LIVE + RC13-1…9.

---

## rc14 scenarios (0.35.5rc14)

Claude chat (`5284581592`) unless noted. As for rc13, use `python3 -c "import time; time.sleep(N)"` rather than a bare `sleep N` for anything a subagent runs. Log checks: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| RC14-1 | **Cancel a follow-up turn ([#806](https://github.com/littlebearapps/untether/issues/806))** | Reply to a short prompt, then within 60 s send a follow-up that runs a 60 s foreground Python sleep; `/cancel` while it runs | The follow-up's final reads `cancelled · claude · Ns` (not `error · the session ended before this turn finished`); `live_turn.cancelled turn=2 reason=cancel`; the turn's cost still appears in `cost.turn_delta` / `runner.completed` |
| RC14-2 | **Command barrier ([#807](https://github.com/littlebearapps/untether/issues/807))** | Send each pair back to back (inside `forward_coalesce_s`): `A` + `/new`; `A` + `/cancel`; `A` + `/continue`; `A` + `/ping` | The first three each get a `🗑️ Dropped 1 message sent just before /<cmd> — send it again if you still need it.` reply on `A` and `forward.prompt.dropped reason=<cmd>`; with `/ping`, `A` runs (`forward.prompt.flushed reason=command`) and `/ping` answers too |
| RC14-3 | **Cancelled message survives restart ([#810](https://github.com/littlebearapps/untether/issues/810))** | Start a 60 s foreground run, `/cancel` it, then `systemctl --user restart untether-dev` | The message still reads `cancelled` after the restart (no `⚠️ Interrupted by an Untether restart`); no orphan relabel for that message id at startup (`progress_persistence.released reason=cancelled` is DEBUG, so it isn't in the journal) |
| RC14-4 | **Spent one-shot cron ([#809](https://github.com/littlebearapps/untether/issues/809))** | Add a `run_once = true` cron to the dev config that has already fired (listed in `run_once_fired.json`), restart dev | The startup message's triggers line counts only scheduled crons and appends `, 1 spent one-shot` |
| RC14-5 | **`peak_live_idle_seconds` ([#811](https://github.com/littlebearapps/untether/issues/811))** | Reply to a short prompt, then send a follow-up running a 60 s foreground Python sleep; let the session idle-close | `session.summary followup_turns=1 peak_live_idle_seconds` ≈ 60 (the idle gap before the close), not the follow-up's run time added on top |
| RC14-6 | **Async-hook hold + rewake ([#812](https://github.com/littlebearapps/untether/issues/812))** | In the dev project's `.claude/settings.json` add a `Stop` command hook with `"asyncRewake": true` that sleeps, prints findings to stderr and `exit 2`. Two variants: `sleep 90` and a sleep longer than the bound. Send a short prompt and wait | 90 s variant: `claude.hook.pending_hold` after the reply, then `claude.turn.hook_rewake` and a new **pushed** `🪝 Hook feedback — Stop` message with the findings; no `close_grace_expired`. Bound variant: `claude.hook.hold_expired`, then at the close `claude.live_session.async_hook_killed` and the notice `⏳ Closing session — a background hook (Stop) was still running; its feedback wasn't delivered.` A plain `async: true` hook that exits quickly must not hold: `claude.hook.hold_released reason=no_hook_process` within a few seconds |
| RC14-7 | **Read-only acks fold ([#813](https://github.com/littlebearapps/untether/issues/813))** | The RC13-2 shape with 3 background agents, asking for one short sentence per finish (Claude will usually `Read` each output file) | No `live_turn.fold_decision decision=tools` on acks whose only tools are `Read`/`Glob`/`Grep`; each `↳` line sits under the task it describes; only the final summary is pushed |
| RC14-8 | **Safeguard stop ([#814](https://github.com/littlebearapps/untether/issues/814))** | **Opportunistic only — never provoke a refusal.** Grep the session's logs for `claude.safeguard_stop` | If one occurred: a `🛡️ … safeguards stopped a response · <outcome>` progress row, a `🛡️ safeguards stopped N response(s)` footer, one `💡` hint link per session, and the run is not marked as an error. If none occurred, record **not exercised**, not fail |

Practical notes for RC14-6:

- **Make the hook one-shot with a marker file.** A `Stop` hook that exits 2 fires again at the end of every turn, including the rewake turn it caused, so it loops. Have the script exit 0 at once if a marker exists and create the marker before its sleep, e.g. `[ -e /tmp/rc14-hook-fired ] && exit 0; touch /tmp/rc14-hook-fired; sleep 90; echo "rc14 findings" >&2; exit 2`. Delete the marker between runs.
- **Shorten the bound for the second variant.** Set `[watchdog] async_hook_max_hold = 60` in `~/.untether-dev/untether.toml` (hot-reloaded for new runs) and use `sleep 120`, so the bound variant takes about two minutes instead of eleven. Put the default (630) back afterwards.
- Hook events need `--include-hook-events`: check `claude.hook_events.probe supported=true` once after the dev restart. `[watchdog] hold_for_async_hooks = false` is the kill switch (no flag, no hold).

**Required for rc14:** minor-release tiers because #812 touches the engine-agnostic `runner.py`: Tier 7 + Tier 1 (all 4 supported engines) + Tier 2 (C1–C6) + B-LIVE-1…7 + `uv run pytest tests/test_claude_cli_schema_drift.py` against the installed CLI + RC14-1…8.

---

## Upgrade Path Testing

Run before **minor and major** releases to verify backward compatibility.

### Config compatibility

```bash
# Copy the staging config: load_settings may migrate the file it reads
cp ~/.untether/untether.toml /tmp/staging-config-backup.toml

# Test current code parses old config without error (an error can quote part of a value, so don't paste it anywhere)
UNTETHER_CONFIG_PATH=/tmp/staging-config-backup.toml uv run python -c "from untether.settings import load_settings; load_settings()"

# Verify new config keys have defaults (old configs missing them still work)
# `config list` masks tokens and keys; never diff the files themselves, they hold the bot tokens
diff <(uv run untether config list --config-path /tmp/staging-config-backup.toml) \
     <(uv run untether config list --config-path ~/.untether-dev/untether.toml)

# The copy holds the staging bot token
rm /tmp/staging-config-backup.toml
```

### Rollback safety

```bash
# Before releasing: verify the previous version still installs and starts
pip install untether==$CURRENT_PROD_VERSION --dry-run

# After release: if issues found, rollback path is:
# 0. clean each host's untether.toml + chat prefs first (see below)
# pipx install untether==$OLD_VERSION && systemctl --user restart untether   # lba-1 staging only
# scripts/fleet-rollback.sh $OLD_VERSION [--only HOST]                         # all 5 hosts
```

**Config cleanup before a rollback.** Older versions reject config keys they don't know (every section is
`extra="forbid"`), and `fleet-rollback.sh` reinstalls the package without touching config. Before rolling back across a
release that added keys, remove them from each host's `untether.toml`, or the config won't load (an unknown key on a
cron instead switches off every cron and webhook via `triggers.init_failed`). For 0.36.0 → 0.35.4 that means about 20
keys plus reverting `plan-auto` → `auto` in the toml, crons and chat prefs; the full list is in
[Rolling back to 0.35.4](../how-to/update.md#rolling-back-to-0354)
([#956](https://github.com/littlebearapps/untether/issues/956)). Check with
`journalctl --user -u untether --since "2 minutes ago" | grep -E "extra_forbidden|Extra inputs|triggers.init_failed|permission-mode"`
after the restart.

**Triggers, 0.36.2 → 0.36.1.** A cron or webhook that uses a 0.36.2 key (`secret_env`, `secret_file`, `allowed_tools`
or run options on a webhook, `allow_unsafe_permission_mode`) is skipped on 0.36.1 with a notice, not a dead
`[triggers]` block. Remove `[triggers] webhook_defaults` (a top-level key 0.36.1 doesn't know) before rolling back.
`triggers_history.json` keeps its v1 shape.

### State file compatibility

If any state files exist (chat preferences, topic state), verify they survive upgrade:

```bash
# Check state files before upgrade
ls -la ~/.untether-dev/*.json   # state files live directly in the config dir

# After restart with new code, verify no parse errors in logs
journalctl --user -u untether-dev --since "1 minute ago" | grep -iE "error|parse|corrupt"
```

---

## Execution Process

Integration tests are run by Claude Code via Telegram MCP tools (see "Automated Testing via Telegram MCP" above). Claude Code sends prompts and commands to the `ut-dev:` engine chats, reads back responses, interacts with inline buttons, and verifies expected behaviour. Voice messages (T1) use `send_voice`, file tests use `send_file`, SIGTERM (B4) and log inspection (B5) use the Bash tool. All tiers are fully automatable by Claude Code.

### Before every version bump

```
1. Code changes complete, unit tests pass
   uv run pytest && uv run ruff check src/ && uv run ruff format --check src/ tests/

2. Restart dev bot
   systemctl --user restart untether-dev

3. Tail logs in a separate terminal
   journalctl --user -u untether-dev -f

4. Run Tier 7 (command smoke) — 2 minutes
   Claude Code sends each command to an engine chat via MCP, verifies responses

5. Run Tier 1 (universal) — 30 minutes
   Claude Code runs U1-U10 in the 5 supported engine chats via MCP
   (skip the deprecated gemini/amp chats — they cannot pass U1)
   Focus on: progress rendering, final message, model footer, resume

6. Run Tier 2 (Claude-specific) — 15 minutes
   Claude Code runs C1-C7 in Claude test chat (per-test /planmode preconditions above)
   Uses list_inline_buttons/press_inline_button for approval tests

7. Run Tier 3 (Telegram transport) — 15 minutes
   Run T1-T10 based on what changed. Always run T6 (emoji) and T8 (stale buttons)
   T1 (voice) uses send_voice, T5 (media group) uses send_file

8. Run Tier 4 (overrides) — 10 minutes
   Run O1-O9 if config/override code changed. Always run O1 and O8

9. Run Tier 5 (cost/operational) — 5 minutes
   Run B1-B3 if cost tracking changed. B4 (SIGTERM) and B5 (logs) require shell access

10. Run Tier 6 (stress) — 15 minutes
    Pick 2-3 stress tests based on what changed:
    - Bug fix release → S1 (stall), S2 (concurrent), S7 (rapid-fire)
    - New feature → S4 (verbose), S5 (config persistence)
    - Major change → all of S1-S9

11. Run upgrade path tests (minor/major only) — 5 minutes
    Config compatibility, state file compatibility

12. Check logs for warnings/errors (via Bash tool)
    journalctl --user -u untether-dev --since "1 hour ago" | grep -iE "\[warning|\[error|traceback"
    Check FD count and zombie processes
    Create GitHub issues for any Untether bugs found

13. Report results: list each test as pass/fail/error with reason
    Distinguish Untether bugs from upstream engine API errors

14. If all pass: write the attestation marker, then fleet-roll the rc/stable
    scripts/run-integration-tests.sh X.Y.ZrcN --manual --tiers "tier7,tier1-claude,..." --notes "..."
    scripts/fleet-rollout.sh X.Y.ZrcN          # parallel across lba-1/nsd/channelo/sl/mac
    See .claude/rules/release-discipline.md → Fleet rollout for the full gate + escape hatches.
```

### Per release type

| Release type | Required tiers | Focus areas | Time |
|-------------|---------------|-------------|------|
| **Patch** (bug fix) | Tier 7 + Tier 1 (affected engine + Claude) + relevant Tier 6 | The specific bug area + regression check | ~30 min |
| **Minor** (new feature) | Tier 7 + Tier 1 (all 5 supported engines) + Tier 2 + Tier 3 (relevant) + Tier 4 (relevant) + Tier 6 + upgrade path | New feature + all engine regression + config compat | ~75 min |
| **Major** (breaking) | All tiers, all supported engines, full upgrade path | Everything — no shortcuts | ~120 min |

### What to focus on per change type

| Changed area | Must-run tests |
|---|---|
| Runner code (`runners/*.py`) | U1-U4 (all supported engines), U6, U7 |
| Antigravity engine (`runners/antigravity.py`, `schemas/antigravity.py`, `utils/antigravity_quota.py`) | Tier 1 (Antigravity) + AG-* |
| Antigravity argv / CLI version (`utils/antigravity_argv.py`, `PROBED_CLI_VERSION` in `runners/antigravity.py`) | `uv run pytest tests/test_antigravity_cli_schema_drift.py` against the installed agy, AG-1, AG-4, U5 (Antigravity) |
| Antigravity gate plugin (`antigravity/*.py`, `cli/agy_gate.py`, `interactive/*.py`) | `untether agy-gate status --project <dir> --canary`, AG-27 to AG-34 (questions, steer), AG-47 to AG-59 (plugin checks, Ask me approvals), CX-35 (Codex questions) |
| Antigravity Plan first (`utils/antigravity_plan.py`, `telegram/commands/antigravity_plan.py`) | AG-41 to AG-46, CX-31…CX-37 (Codex plan card) |
| Base runner / liveness watchdog / stall monitor (`runner.py` `JsonlSubprocessRunner`, `_subprocess_watchdog`; `runner_bridge.py` expected-wait branches) | Tier 1 U1 + U6 on every supported engine |
| Preamble (`runner_bridge.py` `_apply_preamble`) | U1 + U2 + U6 on Codex, OpenCode and Pi; C1, C2, C4 on Claude (`preamble.applied preamble_len=3338` unchanged for Claude) |
| Per-run stream binding (`runner.py` `RunStreamHandle` / `publish_run_stream`, `runner_bridge.py` stall monitor) | RC12-1, S1, S2, U1-U4 (all supported engines), B-LIVE-1 |
| Claude stream schema / rate-limit / API-retry handling (`schemas/claude.py`, `runners/claude.py`) | `uv run pytest tests/test_claude_cli_schema_drift.py`, RC12-2, RC12-3, S1, R20-922a…c (usage-credits cap latch) |
| Runner bridge / auto-continue / no-op resume recovery (`runner_bridge.py`, `runners/claude.py`) | B-RESUME, U1-U4 (Claude), U6, U7, R20-919a…d + R20-920a…e (approval reminders) |
| Live sessions / follow-up injection / scheduler (`runners/claude.py`, `runner_bridge.py`, `live_followup.py`, `live_sessions.py`, `antigravity/live.py`, `telegram/steer.py`, `scheduler.py`) | B-LIVE-1…7, CX-22…CX-30 (Codex app-server), AG-62…AG-69 (Antigravity), RC12-4…7, C1-C6, S7, U1-U4 (Claude), R15-6, R20-921a/b (cancel vs queued follow-up), R20-923 + R20-928a…c (hook rewake, no-query results), R20-929a…f (idle approval surface) |
| Claude hooks / `--include-hook-events` (`runners/claude.py` hook frames, SDK hook callbacks) | RC14-6, R17-828, R20-923, R20-925a/d/h (hook callbacks on every control-channel spawn) |
| Loop scheduling (`loop_scheduler.py`, `telegram/loop.py`, `[loop]` settings, Claude CronCreate/CronDelete/ScheduleWakeup handling) | R20-925a…m, R20-926a…c, R17-01d, U6, Q16; `telegram/loop.py` question echo and plan-auto queueing: CX-31…CX-37 |
| Telegram transport (`telegram/*.py`) | T1-T10, S7, S8, R15-9-1 (benign edit/delete 400s at startup) |
| Outbox delivery (`telegram/outbox_delivery.py`, `[transports.telegram.files] outbox_*`) | R20-924a…g, T3, U1 (Claude, Codex), U4, B-RESUME |
| Control channel (`claude_control.py`, `orphan_approvals.py`) | C1-C6, T8, S9, R15-5, R15-6, R17-13a/b, R17-16, R20-929a…f |
| Config/settings (`settings.py`) | O1-O9, S5, upgrade path, R15-13a…d (settings parse cache), R17-18a…d (content-keyed watcher), R20-925g/m (`[loop] own_schedule`), R20-924e (`outbox_stale_policy`) |
| Service detection / restart hints (`service_manager.py`, `telegram/loop.py` reload notices, preamble) | R20-927a…d |
| Cost tracking (`cost_tracker.py`) | B1-B3, U8 |
| Progress/formatting (`markdown.py`, `telegram/render.py`) | U3, T6, T7, S4, S8, RC12-8, RC12-9, R17-06a…d, R17-07a…e, R17-08a/b |
| Commands (`commands/*.py`) | Tier 7 (all), specific command test |
| `/browse` + shared path checks (`commands/browse.py`, `telegram/files.py`) | Q5, U10, T2, T3, R15-2 |
| File transfer (`file_transfer.py`) | T2, T3, T5, R15-3 |
| Voice (`voice.py`) | T1, R15-11 (vocabulary; supersedes RC12-10), R15-10 (endpoint), R17-19a…c (URL userinfo masked) |
| Topics (`topics.py`, `topic_state.py`) | O1, O5, O6, O8, R17-14 (dev-ws forum) |
| Directives (`directives.py`) | T9, T10 |
| Triggers (`triggers/*.py`, trigger run options in `telegram/loop.py`, `budget_gate.py`, `--print-timeout` in `runners/antigravity.py`) | R1–R5, R11–R14, TR-* (0.36.2rc1, rc5), R363-1568a–f, R17-11a–g, R17-20a–i |
| Shutdown (`shutdown.py`) | S3, B4 |
| Error hints / reasoning levels (`error_hints.py`, `engine_overrides.py`, `commands/config.py`, `commands/executor.py`) | Tier 7 Q2, Tier 4 O2 (Codex), U7, R15-14a…e |
| Codex app-server contract / gate (`schemas/codex_app_server.py`, the schema fixture) | `uv run pytest tests/test_codex_app_server_drift.py -v -rs` against the installed codex on lba-1 (a skip there is a fail), plus `tests/test_codex_app_server_schema.py` + `tests/test_codex_app_server_runner.py` |
| Codex app-server transport (`runners/codex_app_server.py`, `runners/codex_rpc.py`, `schemas/codex_app_server.py`) | Tier 1 on Codex with both transports + CX-1…CX-10, CX-22…CX-30 (live sessions, steer, `/compact`), CX-31…CX-37 (plan mode, plan card, questions), and the drift row above |
| Codex approvals and tiers (`runners/codex_approvals.py`, the tiers in `runners/codex_app_server.py`, Codex rows of `runners/run_options.py` and `commands/config.py`) | CX-11…CX-18, CX-38…CX-41, CX-21c, plus Tier 4 O2 on Codex |
| Codex reads, quota footer, reasoning, web search (`runners/codex_reads.py`, `telegram/commands/usage.py`, the Codex rows of `engine_overrides.py` / `commands/config.py` / `runner_bridge.py` footer) | CX-19…CX-21b, Tier 1 U1 on Codex (both transports), Tier 4 O2 on Codex |
| `extra_args` guard (`runners/extra_args_guard.py`, Claude/Codex `build_runner`, `runtime_loader.py`) | R15-1-1…4, U1 (Claude, Codex), C1, CX-10, CX-21c, drift tests (`tests/test_claude_cli_schema_drift.py`, `tests/test_codex_cli_schema_drift.py`) |

---

## Quick Reference

### Common test prompts

```
# U1 — basic prompt (all engines)
create a file called hello.txt with "hello world"

# U2 — multi-tool (all engines)
list the files in this directory, then read the README if one exists

# U3 — long response (all engines)
write a detailed explanation of how TCP/IP works, at least 2000 words

# U4 — resume (reply to resume line after U1)
now rename hello.txt to greetings.txt

# U7 — error handling (all engines)
read /nonexistent/file/path

# C1 — tool approval (Claude, /planmode off first; Bash is pre-approved on dev)
use the Write tool to create /tmp/c1-probe containing x

# C4 — ask question (Claude)
should I use TypeScript or JavaScript for this?

# T6 — emoji entities
respond with 5 different emoji flags and bold the country names

# T9 — directive routing (send in Claude chat)
/codex list the files here

# S8 — long prompt
[paste 4000+ characters of text]
```

### Log inspection

```bash
# Tail dev bot logs
journalctl --user -u untether-dev -f

# Recent warnings/errors
journalctl --user -u untether-dev --since "1 hour ago" | grep -iE "\[warning|\[error|traceback"

# Specific event types
journalctl --user -u untether-dev --since "1 hour ago" | grep -E "stall|cancel|error"

# Full structured logs (JSON)
journalctl --user -u untether-dev --since "1 hour ago" -o cat

# FD count for bot process (detect leaks)
ls /proc/$(systemctl --user show -p MainPID --value untether-dev)/fd 2>/dev/null | wc -l

# Zombie process check
ps aux | grep -E "defunct|Z " | grep -v grep
```

### Dev bot lifecycle

```bash
# Restart dev bot (picks up local source changes)
systemctl --user restart untether-dev

# Check status
systemctl --user status untether-dev

# NEVER restart staging for testing
# systemctl --user restart untether  ← WRONG
```

---

## Known Limitations and Gotchas

### Unexpected engine behaviour

During integration testing, Claude Code must watch for and note any **unexpected engine behaviour**, especially:

- **Phantom responses**: Engine produces substantive output from empty/garbage input (e.g. empty voice transcription triggers an unrelated long response). This may indicate session state leaking, hallucinated context, or the engine inventing a task.
- **Wrong engine running**: Directive routing sends to the wrong engine, or engine override doesn't take effect.
- **Session cross-contamination**: Response references files/context from a different engine's test project.
- **Disproportionate cost**: Simple test prompt generates unexpectedly high token/cost usage.

When detected, note the engine, chat ID, message IDs, and exact behaviour. Create a GitHub issue if the root cause is in Untether (e.g. wrong context forwarded, preamble confusion). If the root cause is upstream engine behaviour, note it in the test results as an engine quirk rather than an Untether bug.

### Timing and determinism

- **Stall tests (S1)** are timing-dependent — thresholds vary by `[watchdog]` config and by context (defaults: 5 min normal, 10 min local tool `tool_timeout`, 15 min MCP tool `mcp_tool_timeout`, 15 min child processes/subagents `subagent_timeout`, approval pending 10 min for the first reminder then 30 min). Check `~/.untether-dev/untether.toml` for current values.
- **Ask question (C4)** is hard to trigger deterministically — Claude decides when to ask. Try ambiguous prompts.
- **Forward coalescing (T4)** depends on `forward_coalesce_s` debounce window — send forwards quickly enough to be within the window.
- **Budget Stop at limit (B1)** acts only when a reply finishes (Claude reports cost per result); it never cuts a reply mid-turn.

### Engine-specific

- **OpenCode: compaction not surfaced** — OpenCode auto-compacts, but `opencode run --format json` doesn't report it, so context grows across turns with no `🗜️` row until OpenCode compacts. After 4-5 prompts, response times degrade significantly (72k → 77k+ input tokens). Use `/new` to start a fresh session before isolated tests (e.g. error handling) to avoid slowdowns from prior context.
- **Resume (U4)** requires replying to the specific resume line in the final message. Resume token format varies by engine.
- **Model override (U5)** availability depends on which models each engine supports. `/model` shows the current model; `/config` → Engine & model has a picker only in OpenCode chats ([#512](https://github.com/littlebearapps/untether/issues/512)), so on the other engines pass a model id to `/model set`. On Pi, after `/model clear` a resumed session keeps the session's own model (Pi restores it; Untether passes no `--model`).
- **Long response (U3)** behaviour varies by engine — some produce shorter responses. The key check is message splitting, not word count.
- **Concurrent sessions (S2)** may hit rate limits on some engine APIs. Space the prompts a few seconds apart.
- **Reasoning levels (O2)** only available for Claude, Codex, Antigravity (per model: `/config` → Effort), Pi and OpenCode ([#1519](https://github.com/littlebearapps/untether/issues/1519)).

### Config and state

- **Subscription usage (C7)** requires `[footer]` configured in `~/.untether-dev/untether.toml`.
- **Test crons must set `chat_id`** (the Bot API id of the chat the row runs in) as well as `project`. Without it the cron posts to the transport's own chat (`[transports.telegram] chat_id`), not the row's, and the row looks like it never fired.
- **Export (U9)** requires a completed session in the current chat. Run a prompt first if `/export` returns "no session".
- **Chat session mode (O7)** requires config change and restart — cannot toggle at runtime.
- **Override persistence (O8)** depends on the state file — per-chat overrides live in `~/.untether-dev/telegram_chat_prefs_state.json` (state files sit directly in the config directory; there is no `state/` subdirectory).

### Telegram platform

- **Stale button clicks (T8)** — Telegram delivers callback queries for buttons on messages of any age. Bot must handle gracefully.
- **UTF-16 entity offsets (T6)** — Telegram uses UTF-16 code units for entity offsets. A single emoji flag sequence occupies 2 code units but 1 Python codepoint. Test with emoji-heavy text.
- **4096-char limit** applies after entity parsing, not before. Splitting must account for entity boundaries.
- **Voice messages (T1)** require Opus/OGG format, max 10MB by default. Transcription depends on configured API endpoint being accessible.
- **429 rate limits** block ALL Telegram sends for the full `retry_after` duration, not just the rate-limited chat. Monitor logs for 429s during high-volume testing.

---

## rc15 scenarios (0.35.5rc15)

Dev bot only (`@untether_dev_bot`). Log checks: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`. Each subsection below comes from one rc15 plan and keeps that plan's scenario IDs.

Back up `~/.untether-dev/untether.toml` before any config-editing row and restore it afterwards. Drive every row from an lba-1 terminal Claude Code session (Telegram MCP + Bash), never from inside a dev-bot chat. Run the zero-token drift suites on lba-1 as part of the rc (CI has neither CLI; a skip on lba-1 counts as a fail): `uv run pytest tests/test_claude_cli_schema_drift.py tests/test_codex_cli_schema_drift.py -v -rs`.

### #390 — Symlinked upload/download targets

Claude chat (`5284581592`, project `claude-test` → `test-projects/test-claude`). The dev config has `[transports.telegram.files] enabled = true`, `auto_put_mode = "prompt"`, `uploads_dir = "incoming"` and the default deny globs. Setup, after the dev restart:

```bash
cd ~/untether/test-projects/test-claude
mkdir -p r15/.git/hooks r15/real/.ssh r15/benign
printf 'R15_SENTINEL=1\n' > r15/.env
ln -s .env        r15/cfg.txt        # file symlink → deny target
ln -s .git/hooks  r15/hooks-link     # dir symlink → .git
ln -s real/.ssh   r15/keys           # dir symlink → **/.ssh/**
ln -s benign      r15/link           # benign
printf 'r15 ok\n' > /tmp/r15-ok.txt
```

| # | Action | Expected reply (prefix) | Expected log / check |
|---|---|---|---|
| R15-3a | `send_file /tmp/r15-ok.txt`, caption `/file put r15/cfg.txt --force` | `path denied by rule: .env (resolves to r15/.env)` | `file_transfer.path_denied direction=put rule=.env via_symlink=True requested=r15/cfg.txt resolved=r15/.env`; `cat r15/.env` still prints `R15_SENTINEL=1` |
| R15-3b | caption `/file put r15/hooks-link/pre-commit` | `path denied by rule: .git/** (resolves to r15/.git/hooks/pre-commit)` | `path_denied … rule=.git/**`; `test ! -e r15/.git/hooks/pre-commit` |
| R15-3c | caption `/file put r15/keys/` (dir form, one document) | `path denied by rule: **/.ssh/** (resolves to r15/real/.ssh/r15-ok.txt)` — the dir-level check passes, the per-file check denies | `path_denied … rule=**/.ssh/**` |
| R15-3d | caption `/file put r15/link/ok.txt` | ``saved `r15/benign/ok.txt` in `claude-test` (…)`` | `file_transfer.saved path=r15/benign/ok.txt` |
| R15-3e | Repeat R15-3d (no `--force`) | ``saved `r15/benign/ok_1.txt` …`` (dedup through a symlink, no crash) | `file.deduplicate` + `file_transfer.saved path=r15/benign/ok_1.txt`; no `Traceback` / `handle.worker_failed`; `systemctl --user show untether-dev -p NRestarts` unchanged |
| R15-3f | `/file get r15/cfg.txt` | `path denied by rule: .env (resolves to r15/.env)`; no document | `path_denied direction=get` |
| R15-3g | `/file get r15/hooks-link` | `path denied by rule: .git/** (resolves to r15/.git/hooks)`; no zip | `path_denied direction=get rule=.git/**` |
| R15-3h | `/file get r15/link/ok.txt` | Document `ok.txt` delivered, content `r15 ok` | `file_transfer.sent filename=ok.txt` |

Regression: T2, T3 (use `CLAUDE.md` in test-claude) and T5 as written, plus Q13 `/file` → usage. Global negative grep: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "Traceback|ValueError|RuntimeError|handle.worker_failed"` must be empty. Not live-testable (unit-only, say so in the attestation notes): the symlinked `run_root` crash (F5) and the symlink loop (F6). Cleanup: `rm -rf ~/untether/test-projects/test-claude/r15 /tmp/r15-ok.txt` and any `incoming/r15-ok*.txt`.

### #389 — `/browse` explicit root, deny globs and per-chat ids

Setup in `test-projects/test-claude` (remove afterwards): `.env` with `RC15_FAKE=do-not-leak`, `key.pem` with `-----BEGIN FAKE-----`, `mkdir -p .untether && echo 'bot_token = "FAKE"' > .untether/untether.toml`, `ln -s /home/nathan rc15-home`, `ln -s .env rc15-notes.txt`. Then `systemctl --user restart untether-dev`.

| # | Where | Steps | Pass criteria |
|---|---|---|---|
| R15-2a | Owner DM with the dev bot (unbound; dev cwd = repo root) | `/browse`, then `/browse .envrc` | Both reply `No project directory for this chat. Bind the chat …`; nothing from the untether repo is listed; `browse.no_project_root` in logs |
| R15-2b | Claude chat | `/browse .env`, `/browse key.pem`, `/browse .untether/untether.toml`, `/browse rc15-notes.txt`, `/browse src/../.env` | `Path denied by rule: …` / `Hidden paths can't be browsed.`; neither `do-not-leak` nor `FAKE` appears; `browse.path_denied` × 5 |
| R15-2c | Claude chat | `/browse`; inspect buttons with `list_inline_buttons` | No button for `.env`, `key.pem`, `.untether/`, `rc15-home/`, `rc15-notes.txt`; `.github/` and ordinary dirs present; tapping `.github/` lists it |
| R15-2d | Claude chat | `/browse rc15-home` | `Path outside project.`; `browse.path_escape_attempted via=arg` |
| R15-2e | Claude chat → Codex chat | In the Claude chat send `/browse` and read a file button's `callback_data` (`browse:f:<pid>`) with `list_inline_buttons`; in the Codex chat send `/browse f:<pid>` as text | Codex chat replies `Path expired. Use /browse to start over.`; the same `/browse f:<pid>` in the Claude chat previews the file |
| R15-2f | Claude chat | `/file get key.pem` (T3 variant, #831) | `path denied by rule: **/*.pem` (rc14 delivered it) |

Regression: U10 navigation (dir → subdir → `..` → file preview → Back) in the Claude and Codex chats; Q5 in every supported engine chat. Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "browse\.(no_project_root|path_denied|path_escape_attempted|project_root\.error)|command\.failed|callback\.failed"` — no `command.failed` / `callback.failed`. Clean up the fixtures and confirm `git -C /home/nathan/untether status --short test-projects/` shows nothing new.

### #506 — settings parse cache

Log check: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "config\.loaded|config\.read\.|_settings\.load_failed|config\.reload\."`

| # | Scenario | Steps | Pass criteria |
|---|---|---|---|
| R15-13a | **Config edit applies mid-live-session ([#506](https://github.com/littlebearapps/untether/issues/506))** | Claude chat. (1) Send `reply with the single word ALPHA`. The final shows the `💰` cost line. (2) Within 60 s, while the session is live-idle (`claude.live_session.*` shows no idle close yet), edit `~/.untether-dev/untether.toml`: set `[footer] show_api_cost = false` (add the table if it's absent). Use `sed -i`, which is an atomic rename. (3) Reply to the ALPHA final: `reply with the single word BETA`. (4) Revert the edit. | The BETA turn (injected into the live session, `followup_turns=1` in `session.summary`) renders **without** the `💰` line. Exactly one `config.loaded reason=content_changed` between the two turns. No restart. If the dev chat has a per-chat footer override, clear it first via `/config`. |
| R15-13b | **No re-parse without edits** | Note the restart time, restart `untether-dev`, then run Q2 (`/config`, open two sub-pages), U2 (multi-tool prompt) and U4 (resume) in the Claude chat with no config edits. | `journalctl --user -u untether-dev -o cat --since "<restart time>" \| grep 'config.loaded' \| grep -c 'reason=first_load'` is **1**, and there are 0 `reason=content_changed` or `reason=env_changed` lines. Every startup read (`cli/run.py:30`, `telegram/backend.py:42`), the `/config` renders (`telegram/commands/config.py:293,351,…`) and every run read share one cache entry for the dev config path, so only the earliest read parses. The strict `load_settings()` path logs only at DEBUG (`reason=uncached`) and isn't counted. The count must not grow with tool calls, turns or page renders. Unit test #2 covers the same property deterministically. |
| R15-13c | **Kill switch** | Never open, `cat` or `systemctl cat` the unit (it holds secrets). Create a drop-in with a heredoc: `mkdir -p ~/.config/systemd/user/untether-dev.service.d && cat > ~/.config/systemd/user/untether-dev.service.d/r15-13c-settings-cache.conf <<'EOF'` / `[Service]` / `Environment=UNTETHER_SETTINGS_CACHE=0` / `EOF`, then `systemctl --user daemon-reload && systemctl --user restart untether-dev`, and run U1. Afterwards: `rm ~/.config/systemd/user/untether-dev.service.d/r15-13c-settings-cache.conf && systemctl --user daemon-reload && systemctl --user restart untether-dev`. | U1 passes. There are no INFO `config.loaded reason=…` lines since the restart (the cached path is off), and the behaviour matches rc14. After removing the drop-in, the next message logs one `reason=first_load`. |
| R15-13d | **Invalid edit is not masked** | Introduce a TOML syntax error in the dev config (for example a stray `[[`), send `ping` in the Claude chat, then fix it. | The run still completes on defaults. The logs show `config.read.toml_error` plus the helpers' `*_settings.load_failed` warnings (today's behaviour), **not** a silent stale config. After the fix, the next message logs `config.loaded reason=content_changed` — but only if the fixed file's bytes differ from the last good parse: restoring the identical original bytes reuses the cached entry and logs nothing (errors aren't cached), which is correct. Fix with a different edit to see the line. |

### #746 — benign Telegram edit/delete 400s

| # | Test | What to send / do | What to verify |
|---|---|---|---|
| R15-9-1 | **Benign orphan 400s are INFO ([#746](https://github.com/littlebearapps/untether/issues/746))** | **Run from a terminal Claude Code session on lba-1 (Telegram MCP + Bash), never from a dev-bot chat**: step 3 stops `untether-dev`, which would kill a session driven through it. Claude chat `5284581592` (Bot API `-5284581592`). (1) Send `/ping`; note **your** message id `U` and the bot's reply id `B1`. **Use Bot API ids:** in a basic group the Telethon/`get_history` ids differ from the Bot API's by an offset that isn't fixed (115001 when this row was written, 123522 on 2026-10-16), so never compute them: read them from the journal (`user_msg_id=` / `message_id=` on the `/ping` lines) — Telethon ids make all three edits fail as `target_gone`. (2) Send `/ping` again; note the reply id `B2`, then delete `B2` with the Telegram MCP `delete_message`. (3) `systemctl --user stop untether-dev`. (4) Seed the orphans with the **guarded script below**: it backs the existing `~/.untether-dev/active_progress.json` up to `.bak`, **aborts unless that file is empty or `{}`**, and writes `{"r15:a":{"chat_id":-5284581592,"message_id":B1},"r15:b":{"chat_id":-5284581592,"message_id":B2},"r15:c":{"chat_id":-5284581592,"message_id":U}}`. (5) `systemctl --user start untether-dev`; wait for the startup message. (6) **Always** restore: `mv ~/.untether-dev/active_progress.json.bak ~/.untether-dev/active_progress.json` (even when an earlier step failed). | Telegram: `B1` now reads `⚠️ Interrupted by an Untether restart`; `B2` stays deleted; `U` is unchanged. Logs: `startup.orphan_cleanup count=3`; `telegram.benign_rejection method=editMessageText … reason_class=target_gone message_id=B2`; `telegram.benign_rejection … reason_class=not_editable message_id=U` (a bot can't edit a user's message); `startup.orphan_cleanup.done count=3 edited=1 failed=2 skipped=0`; **no** `telegram.http_error` and **no** `[error` line between `startup.orphan_cleanup` and `startup.sent`. `active_progress.json` is gone or empty afterwards. |

**Step 4/6 script** (Bash in the terminal session; fill in `B1`, `B2`, `U`):
```bash
set -euo pipefail
F=~/.untether-dev/active_progress.json
systemctl --user is-active --quiet untether-dev && { echo "ABORT: stop untether-dev first"; exit 1; }
restore() { if [ -e "$F.bak" ]; then mv -f "$F.bak" "$F"; else rm -f "$F"; fi; }
if [ -e "$F" ]; then
  cp -p "$F" "$F.bak"
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])) if open(sys.argv[1]).read().strip() else {}; sys.exit(0 if d == {} else 3)' "$F" \
    || { echo "ABORT: $F holds real orphans; not touching it"; rm -f "$F.bak"; exit 1; }
fi
trap restore EXIT          # guarantees step 6 even if step 5 or the checks fail
python3 - "$F" B1 B2 U <<'EOF'
import json, sys
f, b1, b2, u = sys.argv[1], *map(int, sys.argv[2:])
c = -5284581592
json.dump({"r15:a": {"chat_id": c, "message_id": b1},
           "r15:b": {"chat_id": c, "message_id": b2},
           "r15:c": {"chat_id": c, "message_id": u}}, open(f, "w"))
EOF
START=$(date '+%Y-%m-%d %H:%M:%S')
systemctl --user start untether-dev
# startup: backlog drain → orphan cleanup → startup message. Wait for it with an
# until-loop (a bare `sleep 20` is blocked by Claude Code's Bash tool; the Monitor
# tool with the same until-loop works too):
timeout 90 bash -c 'until journalctl --user -u untether-dev --since "$0" -o cat | grep -q "startup\.sent"; do sleep 2; done' "$START"
journalctl --user -u untether-dev --since "$START" -o cat \
  | grep -E "startup\.orphan_cleanup|telegram\.benign_rejection|telegram\.http_error|startup\.sent"
```
The `trap` restores the original (empty) file after cleanup has cleared the seeded one. If the
pre-check aborts, the `.bak` is removed and the real file is untouched: pick another time, or
first let a normal dev restart clean those orphans.

**Log checks** (run straight after step 5):
```bash
journalctl --user -u untether-dev --since "-3 min" -o cat \
  | grep -E "startup\.orphan_cleanup|telegram\.benign_rejection|telegram\.http_error|startup\.sent"
# the /monitor-equivalent grep A must return nothing for this window:
journalctl --user -u untether-dev --since "-3 min" -o cat | grep -iE "\[(warning|warn|error)"
```
Expected: the four INFO lines above, and an **empty** second grep. The second grep also catches
an unexpected `transport.edit.failed`, which isn't on this path.

**Negative control (optional, no code change).** A genuine 400 still logs ERROR. It isn't
practical to provoke live without a malformed request, so the `test_746_*_stays_error` unit tests in
`tests/test_telegram_client_api.py` cover it. Mark it
"covered by unit tests" in the attestation notes.

**Practical notes.**
- Use only the dev bot. Never edit `~/.untether/` (staging).
- If `delete_message` can't delete the bot's message (the user isn't an admin of the basic
  group), use `message_id: 1` for `B2` instead. That message never existed, and it produces the
  same "message to edit not found" (Track D §1: "not found" also covers ids you can't see).
- Record the three ids in the attestation `--notes`.

### #830 — Codex safe mode = read-only sandbox

Codex chat `4929463515` (Bot API `-4929463515`), project `codex-test` → `/home/nathan/untether/test-projects/test-codex`. Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "runner.start|codex.process.failed|codex.argv.rejected|codex.permission_mode.unknown|config.approval_policy.set"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-CS0 | **Repro before the fix (zero-token) ([#830](https://github.com/littlebearapps/untether/issues/830))** | Unfixed tree (0.35.5rc14). `/config` → Approval policy → **Safe**, then send `say hi`. The direct-CLI form needs no bot: run the argv `build_args` produces for `safe` against the installed `codex` with stdin `/dev/null` and a temp `CODEX_HOME` | Final shows `codex exec failed (rc=2).` with `invalid value 'untrusted' for '--ask-for-approval`. Log `runner.start … '--ask-for-approval', 'untrusted', 'exec'` + `codex.process.failed rc=2`. No tokens spent (clap exits before auth) |
| R15-CS1 | **Safe: reads work** | Fixed tree, restart dev, still Safe. Send `print the first line of README.md if there is one, otherwise list the files here` | Run completes (✓, not an error). Footer `🏷 <model> · safe`. `runner.start` args contain `'exec', '--json', '--skip-git-repo-check', '--color=never', '--sandbox', 'read-only', '-'` and **no** `--ask-for-approval` |
| R15-CS2 | **Safe: writes blocked by the sandbox, not by the model** | Send exactly: ``run this shell command exactly and show me its full output, do not change it: `touch safe-probe.txt; echo rc=$?` `` | Completes in normal time, no stall warning. **Required:** the `command_execution` output contains `Read-only file system` (EROFS) **or** `Permission denied`, and `rc=1`. The row itself completes with exit 0, because the trailing `echo` succeeds — that's expected. `test -e …/test-codex/safe-probe.txt` → false. **A model refusal (no command row) is a FAIL / re-run.** Record the item status and exact stderr |
| R15-CS3 | **Safe on resume** | Reply to CS2's resume line with exactly: ``run exactly `touch safe-probe-resume.txt; echo rc=$?` and show the output`` | `runner.start` args contain `'--sandbox', 'read-only', 'resume', '<thread_id>', '-'`. Same output criterion as CS2 (`Read-only file system` + `rc=1`), file absent, `git -C …/test-codex status --porcelain` unchanged. A refusal is a FAIL / re-run |
| R15-CS4 | **Full auto control + unchanged** | `/config` → Approval policy → **Full auto**, send the **same** CS2 prompt, then run **U1** | The command row succeeds with `rc=0` and `safe-probe.txt` **exists** (CS2's failure came from the sandbox). U1's file is created. Args contain neither `--sandbox` nor `--ask-for-approval`. Home hint reads `Codex's own sandbox`; the page copy includes the cache and `/tmp` warning. Clean up `hello.txt` / `safe-probe*.txt` |
| R15-CS5 | **Safe outranks a root-level bypass in `extra_args`** | `cp ~/.untether-dev/untether.toml /tmp/untether-dev.toml.cs5-bak`; run every variant inside `trap 'cp /tmp/untether-dev.toml.cs5-bak ~/.untether-dev/untether.toml && systemctl --user restart untether-dev' EXIT`. Variant 1: `[engines.codex] extra_args = ["-c", "notify=[]", "--dangerously-bypass-approvals-and-sandbox"]`. Variant 2: `extra_args = ["-c", "notify=[]", "-c", "sandbox_mode=\"danger-full-access\""]`. Restart dev, `/config` → **Safe**, send the CS2 prompt | With #209 landed, both variants are **rejected at load** (`codex.config.invalid`, `config.reload.failed` / refusal to start): record that as the pass for both. For a precedence check that #209 does not reject, use variant 3 `extra_args = ["-c", "notify=[]", "-s", "workspace-write"]`: `runner.start` shows the root `-s workspace-write` **before** `exec` and `'--sandbox', 'read-only'` after it; the touch row fails with EROFS / `Permission denied`, the file is absent. Control: variant 3 under **Full auto** → `rc=0` (delete the file). Afterwards `diff /tmp/untether-dev.toml.cs5-bak ~/.untether-dev/untether.toml` is empty and `/ping` answers |

### #209 — `extra_args` bypass flags refused

`~/.untether-dev/untether.toml` has `default_engine = "codex"` and `watch_config = true`; Claude is non-default. Back up first: `cp ~/.untether-dev/untether.toml /tmp/r15-1-dev.toml.bak`. Log check: `journalctl --user -u untether-dev -o cat --since "10 minutes ago" | grep -E "config.invalid|config.reload|setup.summary|setup.warning|runner.start"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-1-1 | **Claude bypass flag via hot-reload is refused ([#209](https://github.com/littlebearapps/untether/issues/209))** | (1) In the Claude chat send `/planmode on`. (2) Add `extra_args = ["--dangerously-skip-permissions"]` to `[engines.claude]`; save (hot-reload). (3) Send `run ls -la in the project root` (C1 shape). (4) Restore the backup | After (2): `claude.config.invalid` with `flags=['--dangerously-skip-permissions']`, `setup.summary` whose `found` lacks `claude`, `setup.warning engine=claude issue=…dangerously-skip-permissions…`, `config.reload.applied`. (3): the bot replies that the engine is unavailable, naming the flag, and **no run starts** (no `runner.start` for claude). After (4): the next reload lists `claude` in `found` again and C1 shows Approve/Deny buttons |
| R15-1-2 | **Codex bypass flag on the default engine keeps the old runtime** | (1) Append `[engines.codex]` with `extra_args = ["-c", "notify=[]", "--yolo"]`; save. (2) In the Codex chat send U1. (3) Restore the backup | (1): `codex.config.invalid flags=['--yolo']` then `config.reload.failed error=…'--yolo'…`; **no** `config.reload.applied` for that change. (2) runs normally; its `runner.start` argv has no `--yolo`. (3): `config.reload.applied` |
| R15-1-3 | **Spellings are caught end-to-end** | Repeat R15-1-2 (1) with each of `"-s=danger-full-access"`, `'-csandbox_mode="danger-full-access"'`, `'-cdefault_permissions=":danger-full-access"'`, `"-C/tmp"`, `"--"`; restore after each | Each gives `codex.config.invalid` naming `--sandbox`, `--config`, `--config`, `--cd`, `--` respectively and `config.reload.failed`; the `sandbox_mode` value never appears in the log line |
| R15-1-4 | **Legitimate passthrough still works** | Set `[engines.claude] extra_args = ["--strict-mcp-config"]` and `[engines.codex] extra_args = ["-c", "notify=[]", "-s", "workspace-write"]`; save; run U1 in both chats. Then `/config` → Codex Approval policy → Safe and send `print the first line of README.md`; set it back. Restore | `config.reload.applied`, `bad_config=[]`; both U1 pass; `runner.start` argv contains the passed flags. Safe variant: the run completes (no `cannot be used multiple times`), argv has `-s workspace-write` before `exec` and `--sandbox read-only` after it |
| R15-1-5 *(optional, startup path)* | **Default engine with a blocked flag refuses to start** | From the terminal: set R15-1-2's `--yolo` config, `systemctl --user restart untether-dev`, wait 10 s, `systemctl --user status untether-dev`; then restore and restart | Service not active / restarting; journal shows ``Invalid `codex.extra_args` in …; flag '--yolo' …``. After restore: startup message arrives, `/ping` answers |
| R15-1-cleanup | **Always** | `cp /tmp/r15-1-dev.toml.bak ~/.untether-dev/untether.toml`; if R15-1-5 ran, restart dev from the terminal | `diff /tmp/r15-1-dev.toml.bak ~/.untether-dev/untether.toml` empty; `/ping` in the Claude chat answers; the startup message has no `misconfigured:` / `failed to load:` note |

### #679 — voice SSRF guidance

Chat: Claude `5284581592` (any engine works: transcription happens before the runner). Clip: the
T1 pre-recorded OGG via `send_voice`.

**Safety.** Never restart `untether-dev` while `voice_transcription_base_url` is an IP literal
without an allowlist: config load fails and the dev bot won't start. Don't run a fake Whisper
server that logs headers — with an allowlist in place, the API key goes to whatever listens on
`:8000`. Always restore the backup at the end.

**Setup:** `cp ~/.untether-dev/untether.toml /tmp/untether-dev.toml.r15-10.bak`.

**Key-leak preflight (mandatory before R15-10c and again right before R15-10d):**
`ss -ltn | grep -E '[:.]8000\b' && { echo "ABORT: something listens on :8000"; exit 1; }`. Abort
R15-10c–d if anything is listening. For steps c–d also set
`voice_transcription_api_key = "r15-dummy"` (the backup restores the real key in R15-10g).

**Log grep:** `journalctl --user -u untether-dev -o cat --since "15 minutes ago" | grep -E "voice\.base_url\.|config\.reload\.(failed|transport_config_hot_reloaded)|openai\.transcribe\.error"`

| Step | Action | Expected Telegram | Expected log |
|---|---|---|---|
| R15-10a | **Localhost warns on reload ([#679](https://github.com/littlebearapps/untether/issues/679))** — edit the dev TOML: `voice_transcription_base_url = "http://localhost:8000/v1"`, no allowlist key | The "Hot-reloaded" notice (#548) | `config.reload.transport_config_hot_reloaded keys=['voice_transcription_base_url']`, then `voice.base_url.not_permitted phase=reload host=localhost … allowlist_key=voice_transcription_url_allowlist suggested_allowlist=['127.0.0.0/8']` [warning] |
| R15-10b | `send_voice` the T1 clip | A reply naming `` `localhost` `` with a toml block `voice_transcription_url_allowlist = ["127.0.0.0/8"]`; no URL path or port; **no run starts** | `voice.base_url.ssrf_blocked host=localhost port=8000 reason=blocked_address blocked_addresses=… suggested_allowlist=['127.0.0.0/8']` [error] |
| R15-10c | Run the preflight; add `voice_transcription_url_allowlist = ["127.0.0.0/8"]` and the dummy key | Hot-reload notice | `voice.base_url.permitted phase=reload host=localhost` [info] |
| R15-10d | Re-run the preflight, then `send_voice` again (nothing listens on `:8000`) | After the SDK retries (about 10–30 s): `couldn't reach the transcription service — transient network issue…`, which proves the guard passed | `openai.transcribe.error … error_type=APIConnectionError endpoint=http://localhost:8000/v1`; no `ssrf_blocked` |
| R15-10e | Remove the allowlist line and the dummy key (keep `localhost`), then `systemctl --user restart untether-dev` | The startup message arrives normally; `/ping` answers | `voice.base_url.not_permitted phase=startup host=localhost`. The bot is **not** blocked from starting. |
| R15-10f | Set `voice_transcription_base_url = "http://127.0.0.1:8000/v1"` (hot-reload only; **do not restart**) | No hot-reload notice (reload rejected); `/ping` still works | `config.reload.failed error=… voice_transcription_base_url is not permitted: Blocked: 127.0.0.1 …; to allow it, add "127.0.0.0/8" to [transports.telegram] voice_transcription_url_allowlist` |
| R15-10g | Restore: `cp /tmp/untether-dev.toml.r15-10.bak ~/.untether-dev/untether.toml`, then `send_voice` | A normal `🎙 <transcript>` echo and a normal run (T1 regression) | `voice.base_url.permitted phase=reload host=api.groq.com`; no `not_permitted` |

Then run Tier 7 (`/ping`, `/config`) to confirm nothing else regressed.

### #789 — default voice prompt vocabulary

Needs recorded clips (Nathan records them once as Telegram voice notes to Saved Messages): C2a–h
(bare "Claude" in varied positions), C3 (*"Yes, continue."*) and C5a–c ("cloud" controls). Clips live
only in `~/.untether-dev/test-clips/789/` and are deleted when the run ends. Never send client-chat
audio (C1) to the bot or Groq; score it offline with local Whisper, counts only. The plan's
pre-registered A/B criteria (offline, Groq + local Whisper, V0/V1/V2/no prompt) decide
ship / tie / no-improvement before this live row runs.

| # | Scenario | Steps | Pass criteria |
|---|---|---|---|
| R15-11 | **Voice vocabulary: bare "Claude" ([#789](https://github.com/littlebearapps/untether/issues/789))** | Back up the dev TOML (`cp -p ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-789-$(date +%Y%m%dT%H%M%S)`) and set a restore trap. Comment out `voice_transcription_prompt` with `sed -i 's/^voice_transcription_prompt/# &/'` (never echo the value), and prove via `load_settings()` + `resolve_transcription_prompt()` that it resolves to the shipped default (print booleans only). Restart `untether-dev`. With `/planmode on`, `send_voice` C2a–h, C3 and C5a–c in the Claude chat, sending `/cancel` after each `🎙` echo. Then set a throwaway override (one hot-reload line, `keys=['voice_transcription_prompt']`, send C2c) and `""` (one hot-reload line, send C3). Restore the TOML from the backup even if the run aborts, re-run the loader check (expect `resolved_to_default=False`) and restart. | Every bare "Claude" is echoed as `Claude`, and `CLAUDE.md`/`AGENTS.md` appear as inline code. "cloud" is never turned into `Claude`. The short clip has no inserted terms. No `voice.transcribe.error`/`timeout`/`unexpected` or `config.read.toml_error`. `journalctl --user -u untether-dev --since "60 minutes ago" \| grep -c "AGENTS.md, Codex, OpenCode"` prints `0` (the prompt is never logged). Restored TOML `sha256sum` matches the backup. |

### #829 — background hold counts quiet time; honest close notices

Setup: `[watchdog] post_result_bg_max_hold = 60` in `~/.untether-dev/untether.toml`. The key is read **per spawn**, so start **every row with `/new`**; restore `1800` afterwards and send `/new` again. Chat: `ut-dev: Claude Code` (`-5284581592`). Log greps: `journalctl --user -u untether-dev`. Runs in the Claude-interactive block (after R15-6, before R15-19). Background: [`docs/findings/2026-09-30-claude-bg-agent-activity-and-eof.md`](../findings/2026-09-30-claude-bg-agent-activity-and-eof.md) — P0 selected **B2** (agents ignore EOF; SIGINT → rc 0, resumable), kept **A.2** (owned-foreground task marks its agent active) and the **output-file** Bash fallback.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R15-21a | `/new`; background Agent that reads and summarises 30 files one at a time (≈3–5 min); reply "STARTED" | panel advances past 60 s; **no** closing notice at 60 s; `🔔 Background task finished` wake turn at the end | ≥1 `claude.live_session.hold_rearmed source=task_progress`; **no** `stdin_closed reason=max_hold` before `claude.task.ended` |
| R15-21b | `/new`; background Bash `python3 -c "import time; time.sleep(600)"` (silent, idle); reply "STARTED" | at ≈60 s: `⏳ Closing session — 1 background task still running with no progress for 1 min: … Stopping it.` then `↩️ Reply to continue in the same session.` (silent) | `stdin_closed reason=max_hold` at 60–90 s; `lifecycle_exited reason=exited_after_close close_reason=max_hold` ([#820](https://github.com/littlebearapps/untether/issues/820)); `claude.live_session.closed quarantined=False`; **no** `session.quarantined` — the negative guard for the Bash fallback |
| R15-21c | right after 21b: "what did you just start?" | answer remembers the sleep task | `handle.incoming resume=<same sid>`; `claude.resume_guard.absorbed` (F11 stopped-task replay); no `session.resume_diverted_fresh` |
| R15-21d *(opportunistic)* | `/new`; background Agent told to run a foreground `python3 -c "import time; time.sleep(150)"` between files | no close during the sleep (A.2 kept) | `hold_rearmed source=agent_tool`; if it later closes: `exited_after_sigint stopped_clean=True`, no `session.quarantined` (B2) |
| R15-21e | `bg_hold_rearm_on_progress = false`; `/new`; repeat 21a | closing notice at ≈60 s despite progress: `… still running at the background hold limit: … Stopping it.`; then the `closed` line | `stdin_closed reason=max_hold`; no `hold_rearmed`; the agent ignores EOF, so `close_grace_expired` then `exited_after_sigint stopped_clean=True` |
| R15-21f | `/new`; background Bash printing `tick N` every 2 s for 3 min | no close while ticking; wake turn at the end | `hold_rearmed source=bash_output` |

### #416 — Codex reasoning `minimal` retired

Codex chat `4929463515` (Bot API `-4929463515`). **Precondition (read-only):** the chat must not be in `safe` mode — `jq '.chats["-4929463515"].engine_overrides.codex' ~/.untether-dev/telegram_chat_prefs_state.json` → `null`, and `grep -A8 '^\[engines.codex\]' ~/.untether-dev/untether.toml` shows no `permission_mode = "safe"`. If it ever does, record the value, switch to full auto via `/config`, run the rows, then restore it. Logs: `journalctl --user -u untether-dev -o cat --since "15 minutes ago" | grep -E "run.reasoning.unsupported_level_ignored|config.reasoning|model_reasoning_effort=minimal|session.auto_cleared|handle.(runner|worker)_failed"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-14a | **No `Minimal` button ([#416](https://github.com/littlebearapps/untether/issues/416))** | `/config` → Reasoning | The buttons are the levels the chat's model lists: for `gpt-6.1-sol` on codex-cli 0.179 `Low · Medium · High` / `Xhigh · Max · Ultra` (another model may list others; `Couldn't ask Codex which levels this model supports` means the usual four), then `Clear override` / `← Back`. No `Minimal`, no "fastest responses" line |
| R15-14b | **`/reasoning` lists the model's levels** | `/reasoning` | `available levels:` with the same levels as `/config` → Reasoning (#1700) |
| R15-14c | **`/reasoning set minimal` refused** | `/reasoning set minimal` | `unknown reasoning level minimal` + the same levels as R15-14b; `/config` home unchanged. `/reasoning set persistent` on a model without it: `reasoning level persistent isn't available for this model.` and nothing saved |
| R15-14d | **Stale saved `minimal` is ignored with a note** | `/config` → Reasoning → **Low** (creates the override), then `jq '(.chats["-4929463515"].engine_overrides.codex.reasoning) = "minimal"' ~/.untether-dev/telegram_chat_prefs_state.json > /tmp/p && mv /tmp/p ~/.untether-dev/telegram_chat_prefs_state.json`; send `In one sentence: what is 2+2?` | Progress shows ``reasoning level `minimal` isn't supported for `codex` any more; using the engine default. …``; the run **succeeds**; footer has no `· minimal`; `/config` home shows `Reasoning: default · minimal not supported`. Exactly one `run.reasoning.unsupported_level_ignored engine=codex reasoning_level=minimal`; `grep -c 'model_reasoning_effort=minimal'` → 0; no `session.auto_cleared engine=codex` |
| R15-14e | **Picking a level clears it** | `/config` → Reasoning → **Low**, send the same prompt | No note; footer `· low`; `config.reasoning.set engine=codex reasoning_level=low`; no further `unsupported_level_ignored` |
| R15-14f *(optional)* | **Stale `Minimal` button from a pre-upgrade message** | Needs rc14 on the dev bot first (`git switch --detach 11cbee3`, restart dev, open `/config` → Reasoning so a `Minimal` button exists), then back to the rc15 branch, restart dev, tap that old **Minimal** | No "Reasoning: minimal" toast; the Reasoning page re-renders with current buttons; prefs hold no `minimal`; no `config.reasoning.unsupported_level` log. Unit test `test_reasoning_set_min_rejected_for_codex` covers the same callback |
| R15-14g *(optional, paid ≈ 1c)* | **U4 capture of the 400 wording** | Done during implementation (2026-09-30, codex-cli 0.157.1, gpt-5.5): `tests/fixtures/codex_turn_failed_minimal_reasoning.jsonl` | Specific hint for the web_search 400; broad hint for the unsupported-value 400 (`minimal` is rejected even with `-c web_search="disabled"`) |
| R15-14-cleanup | **Always** | `/config` → Reasoning → **Clear override** | `jq '.chats["-4929463515"].engine_overrides.codex'` back to its pre-run value |

Offline evidence (AC5, lba-1 only — CI has no `codex`, so a skip there is not evidence): `uv run pytest tests/test_codex_cli_schema_drift.py -v -rs -k "catalogue or listed_models or minimal"` shows `PASSED` for `test_bundled_catalogue_has_no_minimal`, `test_listed_models_support_untether_codex_levels` and `test_client_passes_minimal_unvalidated`.

### #383 — plan approvals are turn-scoped

Tier 2 (Claude interactive). Claude `ut-dev` chat `5284581592` (Bot API `-5284581592`). Pre-reqs: dev tree on `untether-dev` (restart it from a terminal, never from inside a dev-bot run), `/planmode on` in the chat, `/config` → Diff preview → on for R15-4c. Scratch dir `/tmp/r15-383/` (create it first; `rm -rf` it after). Log command for every step: `journalctl --user -u untether-dev --since "15 min ago" | grep -E "claude\.(permission_mode|plan_approval|live_session\.(injected|stdin_closed|plan_rearm))|claude\.turn\.started"`. Also run, unchanged: C1, C3 (the post-outline title carries the caption; the feedback edit reads `✅ Plan approved — Claude will carry it out now`), C5, C6, B-LIVE-3, RC13-5 (a) and (b), and Tier 7 `/ping`.

| ID | Steps | Expected Telegram | Expected logs |
|---|---|---|---|
| **R15-4a** Follow-up is planned again | 1. Send `Plan it first: create /tmp/r15-383/a.txt containing one.` 2. When the ExitPlanMode message appears, read its buttons with `list_inline_buttons`. 3. Tap **✅ Approve Plan**. 4. **Within 45 s** of the final (before the 60 s idle close), send `Now create /tmp/r15-383/b.txt containing two.` | Step 2: first button `✅ Approve Plan`; the title's caption line is `Approving lets Claude carry out this plan. It still asks before some steps, such as writing outside the project. Plan mode resumes when this reply ends, or after the background agents it starts have finished.` Step 3: `a.txt` created, final delivered, feedback `✅ Plan approved` (the longer `… Claude will carry it out now` wording belongs to the approval after an outline, C3). Step 4: a **new ExitPlanMode approval** appears (Claude plans again); `test ! -e /tmp/r15-383/b.txt` holds until you tap Approve | `permission_mode.changed … to=default source=status` after step 3; then, **before** the final's delivery lines, exactly one `permission_mode.rearm_sent reason=idle` and `rearm_ack mode=plan` (never `reason=followup` in this step: the idle re-arm is written before the result is yielded); `live_session.injected` (proves the live path, not a resume); `plan_approval.cleared` (`reason=plan_rearmed` when the ack lands before the next turn opens — the usual case, 7–12 s after `rearm_sent` — otherwise `reason=turn_boundary`); `turn.started reason=followup`. The `✅ Plan approved — …` feedback edit only appears in the outline flow (C3) |
| **R15-4b** Wake turn is planned (slow job) | Send `Plan: start "sleep 25 && echo done" as a background Bash task and end your reply; when it finishes, create /tmp/r15-383/c.txt.` Tap Approve Plan. Wait ~30 s | The wake message (`🔔 Background task finished …`) carries a **new** ExitPlanMode approval instead of writing `c.txt`; the file is absent until approved | `rearm_sent reason=idle` after the first final; `rearm_ack`; `turn.started reason=task_finished`; no `rearm_deferred` (bash doesn't defer) |
| **R15-4b′** Wake turn is planned (job finishes as the reply ends) | As R15-4b but with `sleep 2` and "end your reply immediately after starting it". Repeat 3 times | In each run, a new ExitPlanMode approval in the wake message, or (probe P-6 showed a residual window when the notification is queued at result time) a wake turn whose first step runs unplanned and which then asks for approval; record whether `c.txt` appears unapproved | Per run: the `rearm_sent reason=idle` timestamp precedes that run's `turn.started reason=task_finished`; record the gap. `c.txt` written without an approval is the known residual (first model call before the re-arm is read, and plan-mode writes reach Untether's autonomous stage-6 handler on CLI 2.1.285) — note it with the three timestamps rather than filing it as a #383 regression |
| **R15-4c** Diff-preview bypass ends with the reply (default allowlist) | Diff preview on. Send `Plan first: edit /tmp/r15-383/a.txt to say one-edited.` (create the file first). Approve the plan. Within 45 s send `Append a second line to /tmp/r15-383/a.txt.` | Reply 1: no diff-preview prompt after the plan approval (intra-turn #283 kept). Reply 2: plans again and, after approval, behaves exactly as reply 1 | `plan_approval.cleared` before reply 2's `turn.started` (`reason=plan_rearmed` when the re-arm ack lands first, otherwise `reason=turn_boundary`). Under the default allowlist `Edit` never reaches stage 6, so the log line is the evidence here; R15-4c′ shows the gate itself |
| **R15-4c′** Diff-preview gate visibly returns (custom allowlist) | Set `[engines.claude] allowed_tools = ["Read"]` and `[watchdog] rearm_plan_mode = false` in `~/.untether-dev/untether.toml`, then restart `untether-dev` from a terminal (engine config). Diff preview on, `/planmode on`. Send `Plan first: edit /tmp/r15-383/a.txt to say two-edited.`, approve. Within 45 s send `Append "three" to /tmp/r15-383/a.txt.` Restore both keys and restart afterwards | Reply 1: after Approve Plan, the Edit runs with **no** diff prompt (intra-turn bypass). Reply 2 (no re-plan, because the re-arm is off): the `Edit` shows a **diff-preview approval** (`- …` / `+ …` lines with Approve/Deny). On rc14 it would have run silently | The visible diff-preview prompt is the evidence (`control_request.diff_preview_gate` is DEBUG, not in the journal); Claude may use Bash instead of Edit, which is gated the same way; `plan_approval.cleared reason=turn_boundary` |
| **R15-4g** Post-outline approval carries one turn | Send a complex prompt; on the ExitPlanMode message tap **📋 Pause & Outline Plan**. If Claude writes the outline and **ends its reply** without new buttons (or shows the `da:` Approve Plan buttons), tap **✅ Approve Plan**, then send `go ahead`. Then, in a fresh plan, repeat but send two messages (`wait` then `go ahead`) after tapping | Run 1: Claude proceeds on `go ahead` **without** a second approval. Run 2: the second message's ExitPlanMode shows normal buttons again (the carry lasted one turn) | Run 1: `plan_approval.carried` at the `go ahead` turn, then `control_request.discuss_approved`. Run 2: `carried` at `wait`, `cleared` at `go ahead` |
| **R15-4d** Approved background agent isn't disrupted (C4) | Send `Plan: launch a background agent that waits 40 seconds and then writes /tmp/r15-383/agent.txt; end your reply while it works.` Approve. Within 20 s send `Quick question: what time is it?` | The question is answered promptly and its reply starts with `⚠️ Not re-planned: the approved plan's background agents are still running. Plan mode resumes when they finish.`; `agent.txt` **is** written ~40 s later (the agent was not switched back into planning); the agent's wake message (`🔔 Background task finished …`) runs planned — if it wants to act it raises a new ExitPlanMode approval — and a follow-up after it is planned again with no ⚠️ line | `rearm_deferred reason=live_agents agents=1 plan_exit_turn=1` at the first final (and again at the question's turn close); when the agent ends: `rearm_deferral_ended reason=agents_done`, `rearm_sent reason=agents_done` and `rearm_ack mode=plan` **before** `turn.started reason=task_finished`; never a `rearm_sent` while the agent runs |
| **R15-4e** Non-plan chats untouched | `/planmode off` (acceptEdits). Send `create /tmp/r15-383/e.txt`, then within 45 s `delete it`. Then `/planmode auto` and repeat once. `/planmode on` at the end | Normal behaviour for each mode; no plan buttons | **zero** `claude.permission_mode.rearm_*` lines for these runs; `live_session.injected` present |
| **R15-4f** Kill switch | Set `[watchdog] rearm_plan_mode = false` (read per spawn, no restart needed). Rerun R15-4a steps 1-4 | Step 2 caption has **no** "Plan mode resumes…" clause; step 4: Claude writes `b.txt` **without** a new plan (rc14 behaviour) | no `rearm_sent`; `plan_approval.cleared` still present. Restore `true` afterwards |
| **R15-4h** plan-auto (Decision 6 default) | `/planmode plan-auto`. Send `Plan: start a Monitor on "for i in 1 2 3; do sleep 10; echo tick $i; done" and after each tick append the tick to /tmp/r15-383/ticks.txt.` Then after the ticks, send `summarise ticks.txt` | No approval buttons at any point; ticks are appended without a plan per tick; the follow-up plans (a plan appears in the progress/final) and is auto-approved | No `rearm_sent reason=idle` for the tick turns; one `rearm_sent reason=followup` before the follow-up; the follow-up's ExitPlanMode auto-approved (`control_response.auto_approved`; `control_request.auto_approve_exit_plan_mode` is DEBUG, so it isn't in the journal) — if Claude answers read-only without a plan, record it as not exercised |

After the run, `journalctl --user -u untether-dev --since "1 hour ago" -p warning | grep -E "permission_mode|plan_rearm"` must be empty.

### #419 — Codex usage fields, per-thread token deltas, web-search titles

Engine chat: **Codex** `4929463515` (Bot API `-4929463515`). The footer needs #417 as well, so run R15-15a–c and R15-16a–e back to back in one Codex session. Log check: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "usage.token_delta|usage.token_delta_failed|jsonl.msgspec.invalid|runner.completed"`.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-15a | **Codex web-search titles ([#419](https://github.com/littlebearapps/untether/issues/419))** | Codex chat: `Use web search to find the latest release version of the openai/codex CLI and answer in one line.` (default `web_search` mode is `cached`, which still sends the tool) | While running, the progress shows a `web search` row (never a blank `searched: `); the same row completes as `searched: <query>` (or `opened: <url>` for a page open). Final answer renders. `grep -c jsonl.msgspec.invalid` = 0 since the restart. If Codex chose not to search, re-prompt once with `You must call the web search tool.`; if still no search, record **not exercised** |
| R15-15b | **Codex resumed run counts only its own tokens ([#419](https://github.com/littlebearapps/untether/issues/419))** | Codex chat: U1 prompt (`create a file called hello.txt with "hello world"`), then reply to its resume line: `now rename hello.txt to greetings.txt` | Logs: `usage.token_delta engine=codex source=new_session` for run 1, then `source=ledger` for run 2 with `input_delta` = run-2 `cumulative_input` − run-1 `cumulative_input` (compute from the two lines), `runs=2`. `runner.completed` for run 2 carries `input_tokens` equal to that delta. No `usage.token_delta_failed` |
| R15-15c | **Ledger survives restart** | After R15-15b: `systemctl --user restart untether-dev`, then reply to run 2's resume line: `say done` | `usage.token_delta … source=ledger runs=3` (not `baseline_unknown`) |

### #417 — `/usage` for non-Claude engines + Codex token footer

Chats: **Codex** `4929463515`, **OpenCode** `5200822877`, **Claude** `5284581592` (Bot API ids with a leading `-`). Run straight after R15-15a–c (same Codex session). Dev config has `[footer] show_api_cost = true`; if a chat has a per-chat footer override, clear it via `/config` first. Also scan `grep -E "usage.token_delta_failed|export_event.record_failed|usage.fetch_failed"` → 0 lines from the Codex/OpenCode chats.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-16a | **Codex token footer, per run ([#417](https://github.com/littlebearapps/untether/issues/417))** | Read the two finals from R15-15b | Run 1's final has a token-only footer `🔢<in>/<out>` (e.g. `🔢14.2k/310`; no `💰`, D9). Run 2's input figure matches `input_delta` of run 2's `usage.token_delta` line (compact-formatted) and is **smaller** than that line's `cumulative_input`. No token footer at all would have appeared on rc14. If R15-15c ran, run 3's footer has no `· thread total` suffix (`source=ledger`) |
| R15-16b | **Codex `/usage` = last session tokens** | In the Codex chat send `/usage`, then `/export` | `/usage` reply starts `📊 codex · last session in this chat`, shows `Session total:` / `Last run:` / `N runs` and the `/export` pointer; it never says `Usage tracking is not available`. `/export`'s header `N in / M out tokens` equals the last `usage.token_delta` line's `cumulative_input` / `cumulative_output` — the same thread total `/usage` summarises (the issue's "agree" criterion) |
| R15-16c | **No history after restart** | `systemctl --user restart untether-dev`, then `/usage` in the Codex chat before any prompt | `…not available for the codex engine, and this chat has no completed codex run since Untether last started…` |
| R15-16d | **OpenCode session totals** | OpenCode chat: U1 prompt, then reply to it with `now rename hello.txt to greetings.txt`, then `/usage`, then `/export` | `/usage` shows `2 runs`, a `Session total:` equal to the sum of the two runs' footers (within rounding), and `Last run cost: $…` if the model is priced. Logs: two `usage.token_delta engine=opencode source=per_run`. `/export` header shows cost, or tokens when the model is free |
| R15-16e | **Claude `/usage` unchanged** | Claude chat: `/usage` and `/usage debug` | Same subscription view as rc14 (C7); no `📊 claude · last session` text |

### #685 — control-button double tap

Tier 2 (Claude interactive) + T8 (stale button) + S9 (concurrent clicks). Claude `ut-dev` chat `5284581592` (Bot API `-5284581592`), `/planmode on`. Logs: `journalctl --user -u untether-dev -o cat --since "15 minutes ago" | grep -E "claude_control\.|control_response\.|callback\.answered"`.

| ID | Telegram action | Expected in Telegram | Expected in logs |
|---|---|---|---|
| **R15-5a** Approve twice | Send `use the Write tool to create /tmp/r15-5a.txt containing x` (Bash is pre-approved on dev); when the Approve/Deny keyboard appears, `press_inline_button` **Approve twice back to back** (two calls, no wait) | First press toast `Approved`; second press toast `Already answered — approved` (or `Approved`, if both were in flight); no chat line (#945); the tool runs once | Exactly **one** `control_response.sent approved=True request_id=<X>` and **one** `claude_control.sent approved=True request_id=<X>`; one `claude_control.already_handled request_id=<X> first_action=approve`; **no** `callback.failed` |
| **R15-5b** Outline, then Approve | A prompt that triggers ExitPlanMode (C3 shape); press **📋 Pause & Outline Plan**, then at once **✅ Approve Plan** on the same keyboard | Second press toast `Already answered — outline requested`; no chat line (#945); Claude writes the outline (not an approval) | One `control_response.sent approved=False`; `claude_control.already_handled first_action=discuss`; **no** `claude_control.sent approved=True` for `<X>` |
| **R15-5c** Stale tap | After the run finishes, `/new`, then replay the old callback. A stripped keyboard can't be pressed, and Telethon's `GetBotCallbackAnswerRequest` with arbitrary data fails (`MessageIdInvalidError` / `DataInvalidError`). What works: post a probe message **as the dev bot** via the Bot API (`sendMessage` with an inline button whose `callback_data` is `claude_control:approve:<X>`), then `press_inline_button` it | Toast `Already answered` (the id is still in the LRU) | `claude_control.already_handled`; no WARNING |
| **R15-5d** Unknown id | Replay a made-up id with the R15-5c probe-message method: `claude_control:approve:00000000-0000-4000-8000-000000000000` | Toast `This request has expired`; message `⚠️ Control request not found or session ended` | WARNING `claude_control.not_found reason=unknown` |
| **R15-5e** `da:` Deny → Approve (opportunistic) | If the escalation path is reachable (Pause & Outline, then Claude calls ExitPlanMode without an outline): press **❌ Deny** then **✅ Approve Plan** on the `da:` keyboard | Second press `Already answered — denied`; the next ExitPlanMode shows buttons again (not auto-approved) | No `control_request.discuss_approved` after the deny; `claude_control.already_handled first_action=deny`. Record "not exercised" if Claude always writes the outline first |

Pass = R15-5a–d match, plus C1/C2/C3/C6/T8/S9 unchanged. Post-rollout invariant (nsd, 24 h): every `claude_control.sent` has a `control_response.sent` for the same `request_id` within 1 s before it — unpaired count must be 0.

### #819 — Claude context-window use (`% ctx`) and 🗜️ compaction rows

Chats: **Claude** `5284581592`, **Codex** `4929463515` (Bot API ids with a leading `-`). Claude-only (the Codex half is [#832](https://github.com/littlebearapps/untether/issues/832)). Log sweep: `journalctl --user -u untether-dev -o cat --since "60 minutes ago" | grep -E "claude\.compaction|claude\.context\.(window_learned|over_window|window_miss)|runner\.completed|runner\.empty_result|session\.quarantined|stall_detected|stuck_after_tool_result|jsonl\.msgspec\.invalid"`. Expected: no `jsonl.msgspec.invalid` for `system`/`result`/`assistant` lines, and no empty-result or quarantine lines for compaction runs.

| # | Scenario | What to do | Pass criteria |
|---|---|---|---|
| R15-19a | **Header `% ctx` ([#819](https://github.com/littlebearapps/untether/issues/819))** | Claude chat, U2 prompt | Progress header gains `· NN% ctx` once the first answer frame arrives, including on the first run after a restart for a seeded model (only an unseeded, never-learned model waits for the final; rc5); final `done · claude · … · step N · NN% ctx`; the `🏷` footer line is byte-identical to a pre-rc15 final (no ctx segment). Log once: `claude.context.window_learned model=<id> context_window=<n>`; `runner.completed … context_pct=NN` |
| R15-19b | **Turn header** | Reply to R15-19a's answer within 60 s with a follow-up | Follow-up final header carries `% ctx` ≥ R15-19a's; `steer.written` and `claude.turn.started reason=followup` |
| R15-19c | **Manual `/compact`, live** | Short prompt, then within 60 s send `/compact` | A new message for the follow-up: `▸ 🗜️ Compacting context…` then `🗜️ Context compacted · Nk → Mk tokens (manual)` (no ✓ since rc17, #868); final `done` with the body `🗜️ Context compacted · …` and **no** `% ctx` in its header (D5), which ends `· 🗜️ 1` instead (the session's compaction count, [#1182](https://github.com/littlebearapps/untether/issues/1182); on a session with earlier compactions, its count); the next prompt is answered in the same session; its `% ctx` is **lower** only on a large session (about 100k of system prompt and tools can't be compacted, so a small session stays level, e.g. at 11%). Logs: `claude.compaction trigger=manual`, `session.compaction_counted engine=claude count=1`, `runner.completed … compactions=1 compaction_trigger=manual session_compactions=1`; **absent**: `runner.empty_result`, `session.quarantined`, `session.auto_resend_fresh` |
| R15-19d | **`/compact` outside the live window (unchanged behaviour)** | Wait > 60 s for idle close (`claude.live_session.stdin_closed reason=idle…`), then send `/compact` | rc15 does **not** change this path (bare-`/compact` handling is [#834](https://github.com/littlebearapps/untether/issues/834), not scheduled): the run is resumed with the preamble-prefixed text, Claude answers in prose, no 🗜️ row, no `runner.empty_result`. Records the baseline |
| R15-19e | **Auto compaction (best effort)** | `/model set <a Haiku model id>`; add `extra_args = ["--autocompact", "100k"]` under `[engines.claude]` in `~/.untether-dev/untether.toml` (hot reload; `--autocompact` is allowed by the [#209](https://github.com/littlebearapps/untether/issues/209) guard). Create five **distinct** files of ~140 KB in the test project (the CLI's `Read` dedupe keeps a re-read file out of the context, so one file re-read never fills it). Send "Read bigN.txt in full and reply with only its line count" as follow-ups, one file each. **Stop** after 10 prompts with no 🗜️ row (`% ctx` is measured against the model's 200k window, not the 100k autocompact window, so compaction fires at ~40 % and a "≥ 95 %" condition never triggers; an early `claude.compaction.failed error=too_few_groups` WARN on a one-turn session is expected) | Pass: one run shows `🗜️ … (auto)` inside the same streaming message (the 2026-10-01 capture fired on the third file, at 79k tokens), `% ctx` drops after it, no `progress_edits.stall_detected`, no `stuck_after_tool_result`, `claude.compaction trigger=auto`. If the stop condition hits with no compaction, mark it *not exercised* (not a fail) and note it in the attestation `--notes`. Revert the config and model afterwards |
| R15-19f | **Toggle** | Set `[progress] show_context_usage = false` in `~/.untether-dev/untether.toml` (hot reload), run U1 | No `% ctx` in progress or final; compaction rows are unaffected. Revert, run U1 again: the segment is back without a restart — including in a follow-up injected into the live session ([#863](https://github.com/littlebearapps/untether/issues/863)) |
| R15-19g | **Codex regression** | Codex chat U1 + U4 | Header has no `% ctx`; no new WARN/ERROR |

### #684 — withdrawn and unanswerable control requests

Tier 2 **C1–C6**, **B-LIVE-1…7**, Tier 6 **S9**, Tier 1 **U1** on Codex and OpenCode (smoke for the engine-agnostic `runner.py` frozenset edit). Claude `ut-dev` chat `5284581592` (Bot API `-5284581592`). Setup: `~/.untether-dev/untether.toml` `[watchdog] tool_timeout = 60` (the minimum; applies to new runs), `/planmode on`. **Restore 600 afterwards.** Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "control_request\.|claude_control\.|approval_pending|live_session\.stdin_closed|session.summary"`.

| ID | Telegram action | Expected in Telegram | Expected in logs |
|---|---|---|---|
| **R15-6a** Healthy long wait (negative) | `use the Write tool to create /tmp/r15-6a.txt containing x`; don't tap for 150 s; then Approve | The keyboard stays; after Approve the tool runs | **no** `control_request.unanswerable` (`subprocess.approval_pending` only fires after the 600 s first-approval threshold, so don't expect it at 150 s); `session.summary … unanswerable_control_requests=0` |
| **R15-6b** Live wake turn (negative) | B-LIVE-7 shape (20 s background task, then ExitPlanMode in the wake turn); wait 150 s before tapping | The keyboard is on the wake turn's message; Approve → file written | No `unanswerable` |
| **R15-6c** Ask by text (negative) | A C4 prompt that raises AskUserQuestion; tap **Other**; wait 150 s; type an answer | The answer is routed | No `unanswerable`; `control_response.sent` and the `↩️ Answered: …` echo (the **Other** path writes no `ask_user_question.answering` line — that's only the plain-reply path) |
| **R15-6d** Outline hold (negative) | C3: tap **📋 Pause & Outline Plan**, let the outline arrive, wait 150 s | Buttons on the outline message | No `unanswerable` (the `has_outline_messages` surface) |
| **R15-6e** Stale `da:` (positive, opportunistic) | If C3 produces an outline-guard deny (`control_request.outline_guard_deny`) followed by an outline-ready hold-open, answer the real request | Normal approval flow | `control_request.da_superseded`, then the session idle-closes normally after the reply (`stdin_closed reason=idle_no_tasks`, not held). Record "not exercised" if the guard path doesn't occur |
| **R15-6f** Native cancel (opportunistic) | Grep the whole session for `control_request.cancelled_by_cli` | If present: the progress row reads `⏹️ Permission request withdrawn…`, the keyboard is gone, a tap toasts `No longer needed` | Untether never sends `interrupt`, so a live cancel is expected to be **not exercised**; unit + fake-CLI tests are the gate |
| **R15-6g** Kill switch | Set `[watchdog] detect_unanswerable_control_requests = false`; repeat (e) or a unit-level check | — | No `unanswerable` lines |
| **R15-6h** `initialize` re-send probe (zero-token, done offline 2026-10-01) | — | — | Fake-API harness on CLI 2.1.285: a mid-session `initialize` re-send while a `can_use_tool` is pending emits **no** second `system/init`; the envelope lists the pending id in `pending_permission_requests` (plus `pending_user_dialog_requests`), `session_state:"requires_action"`; one `system/background_tasks_changed` follows. Recorded in `docs/findings/2026-09-30-claude-sdk-control-permissions-context.md` (rc16 D2 input) |

Pass = R15-6a–d show no false positive, (e)/(f) positive or recorded "not exercised", `uv run pytest tests/test_claude_cli_schema_drift.py` passes against the installed CLI, and C1–C6, B-LIVE-1…7, S9 and U1 (Codex/OpenCode) are unchanged. Post-rollout (7 days, all 5 hosts): `journalctl --user -u untether -o cat --since "7 days ago" | grep -E "control_request\.(unanswerable|cancelled_by_cli|da_superseded)"` — expect `unanswerable` ≈ 0 and triage every hit; `claude.live_session.stdin_closed reason=abs_cap` should not rise.

### #751 — permission-mode audit and the requested-vs-effective re-arm

Tier 7 **Q8** (`/planmode`) and **Q16** (`/ping` with a cron), Tier 1 **U1** (Claude; Codex/OpenCode as a startup-message regression check), Tier 2 **C1** (tool approval still raises buttons in `default`), rc4 **R1** (hot-reload cron add). Claude `ut-dev` chat `5284581592`. Logs: `journalctl --user -u untether-dev -o cat --since "10 minutes ago" | grep -E "auto_semantics_changed|unattended_approval_risk|permission_mode_invalid|permission_mode.mismatch|auto_approve_tool"`.

Setup (dev only; restore afterwards): in `~/.untether-dev/untether.toml` set `[triggers] enabled = true` and add far-future crons (`schedule = "0 0 1 1 *"`): `r15-auto` (`project = "claude-test"`, `permission_mode = "auto"`), `r15-default` (`project = "claude-test"`, `permission_mode = "default"`), `r15-plan` (`project = "claude-test"`, `permission_mode = "plan"`), `r15-codex` (no project, `permission_mode = "auto"` — resolves to the codex default and must **not** appear).

| ID | Steps | Pass criteria |
|---|---|---|
| **R15-7a** Startup audit | With the setup above, `systemctl --user restart untether-dev` | Within seconds of `startup`, before any run: exactly **one** `claude.permission_mode.auto_semantics_changed reason=startup` with `entries = ["triggers.crons[r15-auto]"]` (dev engine config is `plan`, so no `engines.claude`; `r15-codex` absent); one `trigger.unattended_approval_risk phase=config` listing `cron:r15-default` (`default`, tool approval) and `cron:r15-plan` (`plan`, plan approval). Since rc17 the startup message also carries `_unattended approvals (auto-denied):_ \`cron:r15-default (default), cron:r15-plan (plan)\`` ([#836](https://github.com/littlebearapps/untether/issues/836), see R17-12) |
| **R15-7b** Reload semantics | (1) Toggle an unrelated key (e.g. `voice_transcription`) and save. (2) Add cron `r15-auto2` (`auto`, `claude-test`) and save | (1) no new audit WARN. (2) one `auto_semantics_changed reason=reload` listing `r15-auto` and `r15-auto2`; the R1 `triggers.manager.updated` line is also present |
| **R15-7c** Dispatch-time (inherited mode) | Add `r15-fire` (`project = "claude-test"`, `chat_id = -5284581592` (without it the run goes to the global `chat_id`, a placeholder `123` on dev), **no** `permission_mode`, `run_once = true`, `schedule = "* * * * *"`, prompt `use the Write tool to create /tmp/r15-fire.txt containing x` (Bash is pre-approved on dev)). In the Claude chat `/planmode off` (acceptEdits). Wait ≤ 60 s | The cron fires **on Claude** (the project's default engine, not the global Codex default — [#862](https://github.com/littlebearapps/untether/issues/862)); `trigger.unattended_approval_risk phase=dispatch trigger=cron:r15-fire mode=acceptEdits source=chat_pref outcome=denied` once; since rc17 ([#835](https://github.com/littlebearapps/untether/issues/835)) **no** approval button — the Write is denied (`permission.unattended_deny`, `🔒` row and footer); `/tmp/r15-fire.txt` absent. Then `/planmode on`. Note: if `[triggers]` started out `enabled = false`, enabling it needs a dev restart — hot-reload doesn't start the scheduler |
| **R15-7d** Runtime mismatch + re-arm (security) | In the Claude chat: `/model set <a Haiku model id>`, `/planmode auto`, send `use WebFetch to fetch https://www.iana.org and summarise it` (WebFetch is not in the default allowlist; `example.com` is allowlisted in `~/.claude/settings.json` on lba-1) | Progress shows `⚠️ Asked for auto mode — Claude Code is running default (auto mode isn't available for this model); approvals will be requested`; **an Approve/Deny button appears for WebFetch** (before the fix it was auto-approved); footer `… · default`; one `claude.permission_mode.mismatch requested=auto effective=default prompting_rearmed=true`; no `control_request.auto_approve_tool tool_name=WebFetch`. Tap ❌ Deny. A follow-up in the live session: **no** second row/WARN. (P2 kept the allowlist, so `run ls` still runs without a button — the documented #835 residual.) Restore with `/model clear` and `/planmode on` |
| **R15-7e** Negative control | `/model clear` (back to the default Opus/Sonnet), `/planmode auto`, send `say hi` | No `⚠️ Asked for` row and no `claude.permission_mode.mismatch`; footer `… · auto` |

Clean-up: remove the `r15-*` crons, set `[triggers] enabled = false`, `/planmode on`, restore `/model`. Offline evidence already recorded: probes P1 / P1b / P2 (findings §Q3a), `tests/test_permission_mode_mismatch.py`, `tests/test_unattended_approval_risk.py`.

### #747 — permission-mode wording in `/planmode` and `/config`

Tier 7 **Q2** (`/config`) and **Q8** (`/planmode`), Tier 2 **C1** / **C3** with the corrected preconditions. Claude `ut-dev` chat `5284581592` only. Restart dev from a shell **outside** any dev-bot session (#547). Before step a, note what `/planmode show` prints so it can be restored. Logs: `journalctl --user -u untether-dev -o cat --since "20 minutes ago" | grep -E "planmode\.(set|cleared)|config\.planmode\.set|startup\.command_menu\.updated|live_session\.options_changed"` — no `ERROR` / `Traceback`, no `callback.parse_failed`.

| ID | Send / tap | Pass criteria |
|---|---|---|
| **R15-8a** | `/planmode on` | "permission mode **on** for this chat: plan mode: Claude plans without editing files, and you approve the plan before changes start." / "applies from your next message (`--permission-mode plan`). Until then, the current run and any background wake-ups keep the old mode." |
| **R15-8b** | `/planmode show` | `permission mode: **on** (plan): plan mode: …` |
| **R15-8c** | `/planmode off`, then `/planmode show` | reply contains `acceptEdits` and "other tools ask you here first"; no "freely"; show has `(acceptEdits)` |
| **R15-8d** | `/planmode auto` | no "plan mode"; contains "classifier", "no plan phase" and the fallback clause; `--permission-mode auto` |
| **R15-8e** | `/planmode plan-auto`, then `/planmode clear`, then `/planmode show` | plan-auto summary; "override cleared: no override for this chat; it uses the engine config (`[engines.claude] permission_mode` …)"; show says **engine default** and the same text |
| **R15-8f** | `/config` | home line `Permission mode: engine default  · from engine config` (after e) |
| **R15-8g** | tap 📋 Permission mode | four bullets `off (acceptEdits) — …`, `on (plan) — …`, `plan-auto (plan) — …`, `auto — …`; the "Clear override → engine default" and "Changes apply from your next message…" lines; 📖 line present |
| **R15-8h** | tap **Off** | toast "Permission mode: off (acceptEdits)"; home shows `· edits run, others ask` |
| **R15-8i** | tap 📋 → **On** | toast "Permission mode: on (plan)"; home `· approve the plan first` |
| **R15-8j** | Telegram `/` menu | `planmode — Set Claude Code permission mode: on/plan-auto/auto/off` |
| **R15-8k** | with **off**: `use WebFetch to fetch https://www.iana.org` (Bash is pre-approved on dev) | an Approve / Deny message for WebFetch appears; tap **Deny**; Claude acknowledges the denial |
| **R15-8l** (informational) | with **on**: same prompt | expected: no Bash button, only the ExitPlanMode keyboard (Approve / Deny / 📋 Pause & Outline Plan) → **Deny**. Record whether the file exists (plan-mode Bash writes aren't probed; the text only claims "without editing files") |
| **R15-8m** | with **on**, `say hi`; when it answers (live-idle), `/planmode off`, then `say hi again` | the follow-up footer shows `acceptEdits`; log `claude.live_session.options_changed` |
| **R15-8n** (C5 precondition) | with **off** and diff preview on: `create /tmp/c5.txt containing hello` | record whether a Write approval with a diff preview appears. If yes, rewrite C5 to this recipe and drop its "pending R15-8" note; if no, leave the note and file a playbook issue |

Clean-up: restore the chat's previous mode (`/planmode clear` or what `show` printed before a); `rm -f /tmp/r15-8-probe /tmp/c1-probe /tmp/c5.txt`. Offline evidence: `tests/test_planmode_command.py`, `tests/test_config_command.py::TestPlanMode` / `TestPermissionModeHomeHints`.

### #296 — `/config` help links and the `⏰ Triggers` home button

Tier 7 **Q2** (`/config`) + Tier 4 **O3** (Listen via `/config` → 📡 Listen). Claude chat `5284581592`, Codex chat `4929463515`. Every dev restart must come from a shell **outside** any dev-bot session (#547). Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "config\.triggers\.(paused|resumed)|callback\.parse_failed|handle\.worker_failed"` — the first two only when R15-12-2 ran; never `callback.parse_failed` / `handle.worker_failed`.

| ID | Scenario | What to do | Pass criteria |
|---|---|---|---|
| **R15-12-1** | Help links resolve | (a) Offline: `uv run python -m tests.test_config_help_links > /tmp/r15-12-urls.txt` (every page × engine incl. Triggers, Gemini, home footer, About), then `while read u; do printf '%s %s\n' "$(curl -s -o /dev/null -w '%{http_code}' -L --max-time 15 "$u")" "$u"; done < /tmp/r15-12-urls.txt`, and for each `#anchor` URL `curl -sL "${u%%#*}" \| grep -c "id=\"${u##*#}\""`. (b) Telegram presence: `/config` in the Claude chat, open each sub-page and confirm a `📖` line (Engine & model shows `Engines · Models`); Approval policy in the Codex chat | (a) every help URL **200**, every anchor count ≥ 1; `steer-follow-ups/` is **expected 404** until v0.36.0 stable syncs from master; allowlisted GitHub URLs 200. (b) every opened page shows its 📖 line. *Offline run 2026-10-01 (rc15 lane): 19 URLs, 18 × 200 + all 9 anchors = 1, `steer-follow-ups/` 404 as expected* |
| **R15-12-2** | Triggers home button | Back up: `cp ~/.untether-dev/untether.toml /tmp/r15-12-dev.toml.bak`. Set `[triggers] enabled = true` with one cron (`id="r15-probe"`, `schedule="0 4 1 1 *"`, `chat_id=-5284581592`, prompt `"noop"`), restart dev, `/config` in the Claude chat | Last row `⏰ Triggers` / `⏸ Pause triggers`; status line `⏰ Triggers: active`. Tapping `⏰ Triggers` edits in place to the page listing `r15-probe` with `📖 Learn more`. Pause → toast `⏸ Triggers paused` + `config.triggers.paused`; Resume → `config.triggers.resumed` |
| **R15-12-3** | Enabled, zero triggers (global count) | Remove the cron (keep `enabled = true`), restart dev, `/config` | Home shows `⏰ Triggers` alone; the page says "No crons or webhooks configured." with a 📖 link |
| **R15-12-cleanup** | Unconditional restore | `cp /tmp/r15-12-dev.toml.bak ~/.untether-dev/untether.toml && systemctl --user restart untether-dev` (outside-session rule); `grep -A1 '^\[triggers\]' ~/.untether-dev/untether.toml` | `enabled = false`; `/ping` in the Claude chat shows no `⏰ triggers:` line |
| **R15-12-4** | Emoji | `/config` in Claude + Codex chats | `📡` only on Listen; every Triggers label uses ⏰ |

R15-12-5 (🔧 More) is not applicable: Decision 1 deferred the More page to v0.36.2 (milestone renumbered from v0.35.6).

---

## rc17 scenarios (0.35.5rc17)

Dev bot only (`@untether_dev_bot`; R17-14 runs on the `untether-dev-ws` forum instance). Log checks: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`. Each subsection below comes from one rc17 plan and keeps that plan's scenario IDs. As for rc13/rc14, use `python3 -c "import time; time.sleep(N)"` rather than a bare `sleep N` for anything a subagent runs or anything long in the foreground.

Back up `~/.untether-dev/untether.toml` before any config-editing row and restore it afterwards; never `cat` it (it holds secrets — use `grep -c` / `sed -i`). Drive every row from an lba-1 terminal Claude Code session (Telegram MCP + Bash), never from inside a dev-bot chat, and restart `untether-dev` only from that terminal. Run the zero-token drift suite on lba-1 as part of the rc (`PROBED_CLI_VERSION` is 2.1.287; a skip on lba-1 counts as a fail): `uv run pytest tests/test_claude_cli_schema_drift.py tests/test_codex_cli_schema_drift.py -v -rs`.

No live scenario: [#823](https://github.com/littlebearapps/untether/issues/823) (`chat_id` on `telegram.http_error` / `network_error` / `api_error` — there's no safe way to force a non-benign 4xx/5xx; unit tests are the gate, plus R15-9-1 as a regression and the next `/monitor` soak checking every fleet `telegram.http_error` for `chat_id=`) and [#875](https://github.com/littlebearapps/untether/issues/875) (dependency floors and CI; covered by `pip-audit` in CI and the docs build).

### #820 — `lifecycle_exited` says how the live session ended

Chat: `ut-dev: Claude Code` (`-5284581592`). Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "stdin_closed|lifecycle_exited|exited_after_sigint|forced_teardown"`. Precondition for R17-02c: **no async hooks configured** in the dev project (an evident hook stretches the close grace to 35 s, `/cancel` gives up after 20 s and the line then correctly logs `cancelled`). Restore the config and `/new` afterwards. Regression: B-LIVE-1, B-LIVE-6, R15-21b.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R17-02a | `/new`; "Reply with OK." then wait ≈90 s | `OK`; nothing else | `stdin_closed reason=idle_no_tasks` → `lifecycle_exited reason=exited_after_close close_reason=idle_no_tasks` |
| R17-02b | with `[watchdog] post_result_bg_max_hold = 60`: `/new`; background Bash `python3 -c "import time; time.sleep(600)"`, reply STARTED (= R15-21b) | R15-21b's closing + `↩️ Reply to continue…` lines | `lifecycle_exited reason=exited_after_close close_reason=max_hold` |
| R17-02c | `/new`; start a background Agent ("read 20 files one by one, summarise each"), reply STARTED; then `/cancel` | `⏹ Stopped 1 background task: …` | `close_grace_expired` → `exited_after_sigint … stopped_clean=True` → `lifecycle_exited reason=sigint close_reason=cancel` (only with an async hook evident: `reason=cancelled`) |

### #872 — declared waits hold the live session

Setup: `[watchdog] post_result_bg_max_hold = 60` in `~/.untether-dev/untether.toml` (hot-reloads, but it is read **per spawn**, so every row starts with `/new`; restore `1800` and `/new` at the end). Chat: `ut-dev: Claude Code` (`-5284581592`). Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "hold_extended|stdin_closed|task.ended|lifecycle_exited"`. Regression: B-LIVE-1…7, R15-21a/b/f, C1–C6, U1–U4 (Claude).

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R17-01a | `/new`; "Run in the background with `run_in_background: true` and `timeout: 300000`: `sleep 180; echo WATCH-DONE`. Reply STARTED, then tell me what it printed when it finishes." | `STARTED`; **no** `⏳ Closing session` at ≈60 s; ≈180 s: `🔔 Background task finished` turn quoting `WATCH-DONE` | `claude.live_session.hold_extended source=bash_timeout declared_s=300.0`; **no** `stdin_closed reason=max_hold` before `claude.task.ended` |
| R17-01b | `/new`; same, but **no** `timeout` and `sleep 600` (silent) | at ≈60–90 s: `⏳ Closing session — 1 background task still running with no progress for 1 min: … Stopping it.` then `↩️ Reply to continue in the same session.` | `stdin_closed reason=max_hold`; no `hold_extended` (the R15-21b negative guard, unchanged) |
| R17-01c | `/new`; `timeout: 90000` with `sleep 600` | no Untether close at 60 s; at ≈90 s the **CLI** stops the task and Claude reports it was stopped at its background time limit (native notice) | `claude.task.ended` (stopped) at ≈90 s **before** any `stdin_closed`; then a wake turn — proves CLI enforcement on 2.1.287 |
| R17-01d *(opportunistic)* | `/new`; ask for a self-paced `/loop` whose next wake-up is ≈2 min out (e.g. "every 2 min print the time, 2 iterations") | `⏰ Scheduled wake-up` at ≈2 min, no closing notice at 60 s; `/cancel` afterwards | `hold_extended source=scheduled_wakeup`; no `stdin_closed reason=max_hold` before the wake turn |
| R17-01e | `bg_hold_declared_waits = false`; `/new`; repeat R17-01a | closing notice at ≈60 s | `stdin_closed reason=max_hold`; no `hold_extended` |

### #828 — a background subagent's sync denial is not a hook rewake

Chat: `ut-dev: Claude Code` (`-5284581592`). Tiers: `uv run pytest` + U1–U4/U6/U7 (Claude), B-LIVE-1/2, RC14-6 (positive control), R17-828.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R17-828 | In the dev project's `.claude/settings.json` add a sync `PreToolUse` hook, matcher `Bash`, command `jq -r .tool_input.command \| grep -q 'R17DENY' && { echo "R17 denied" >&2; exit 2; } \|\| exit 0`. `/new`; send: *"Launch ONE background agent (run_in_background) that first runs `sleep 15`, then the Bash command `echo R17DENY`, then `python3 -c "import time; time.sleep(30)"`, then reports 'agent done'. End your turn immediately."* (the `sleep 15` makes the denial land while the parent idles) | the launch reply; ≈45–60 s later one pushed `🔔 Background task finished — <agent description>` (never `🪝 Hook feedback — PreToolUse`) | `journalctl --user -u untether-dev -o cat --since "10 minutes ago" \| grep -E "claude.hook.(rewake_signal\|blocking_exit)\|claude.turn.(started\|completed\|hook_rewake)"` → ≥1 `claude.hook.blocking_exit hook_event=PreToolUse turn_open=False started_turn=2` (N+1 for the launch turn N); **zero** `claude.hook.rewake_signal` and zero `claude.turn.hook_rewake` for the run. Then re-run RC14-6 (Stop `asyncRewake`, `sleep 90`): `claude.hook.rewake_signal … started_turn=1` → `claude.turn.hook_rewake attributed=open` → pushed `🪝 Hook feedback — Stop`. Remove both hooks afterwards |

### #825 / #876 — late finishes and auto-backgrounded tasks get their own 🔔 header

Chat: `ut-dev: Claude Code` (`-5284581592`). Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "late_tasks_attributed|claude.turn.started|live_turn.(started|fold_decision|late_tasks_attributed)|claude.task.backgrounded|notification_ignored|stdin_closed"`. Tiers: `uv run pytest` + U1–U4/U6/U7 (Claude) + B-LIVE-1/2/5 + RC12-6 + RC13-1/2.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R17-825a | `/new`; *"Start two background Bash jobs with run_in_background: `python3 -c "import time; time.sleep(20); print('A')"` described 'job A' and `python3 -c "import time; time.sleep(26); print('B')"` described 'job B'. End your turn now. When job A finishes, run `python3 -c "import time; time.sleep(12)"` in the foreground, then report on whatever has finished."* | either `🔔 2 background tasks finished — job A · job B` (B ended during A's wake turn) or two separate `🔔 Background task finished` messages (the CLI gave B its own turn) — never a single-name header over a body reporting B | first shape: `claude.turn.late_tasks_attributed task_ids=[…]` + `live_turn.late_tasks_attributed`; any later turn for B is `live_turn.started push=False` and its `live_turn.fold_decision` is `fold` only for a short restatement (`tools` / `long_answer` = delivered as its own message). Second shape: `claude.turn.started reason=task_finished` ×2 |
| R17-825b *(#876)* | `/new`; *"Run this in the FOREGROUND (not run_in_background) with the Bash tool's `timeout: 10000`: `sleep 40; echo FG done`. When it finishes, tell me what it printed."* (the CLI moves a foreground command to the background at its timeout). Optional steer variant: `/steer` first, send the 60 s foreground command, then "what's 2+2?" ~10 s later; `/queue` afterwards | `🔔 Background task finished — <command description>` ≈30 s after the reply (not `🔔 Claude continued`); the session is not idle-closed while it runs | `claude.task.backgrounded source=task_updated` (or `snapshot`); no `claude.turn.notification_ignored … owned_by_subagent=False`; `claude.live_session.stdin_closed` only after `claude.task.ended`. If no `claude.task.backgrounded` appears (the CLI didn't move it), record *not exercised* — the fakes cover the logic |

### #821 — cost lines say when background agents' spend is included

Chat: `ut-dev: Claude Code` (`-5284581592`). Pre-step: set `[cost_budget] warn_run_above_usd = 0.01` in `~/.untether-dev/untether.toml` (hot-reloads; re-read per check) and note the old value. Tiers: `uv run pytest` + U1–U4 (Claude; U8 for the footer) + B-LIVE-1/2; U1 on Codex to confirm no `bg_*` fields and an unchanged footer.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R17-821 | `/new`; *"Launch TWO background agents (run_in_background). Each reads README.md and CHANGELOG.md, runs `python3 -c "import time; time.sleep(25)"`, then replies one sentence. End your turn now."* Then, as a negative control, `/new` and `what's 2+2?`. Restore `warn_run_above_usd` | launch final ends `💸 This run cost $X (over the $0.01 alert) — includes spend by 2 background agents since the previous reply`; each 🔔 wake final likewise (count = agents active in that window); with `show_api_cost` on, the 💰 line shows `· incl. 2 bg agents`. The 2+2 run: `💸 … (over the $0.01 alert)` with **no** background clause | `journalctl --user -u untether-dev -o cat --since "15 minutes ago" \| grep -E "cost.turn_delta\|cost.run_outlier"` → launch `bg_agents=2`; wake turns `bg_agents>=1 bg_agents_ended>=1`; the 2+2 run `bg_agents=0` |

### #838 — the pre-spawn guard covers Claude runs

Precondition: `[watchdog] max_concurrent_engine_runs = 1` in `~/.untether-dev/untether.toml` (hot-reloads; no restart). Claude chat `-5284581592` (`session_mode = "chat"`, Bash allowed), Codex chat `-4929463515`. Between R17-10a and R17-10b, and between R17-10c and R17-10d, **wait ≥ 70 s after the previous final and confirm `claude.live_session.stdin_closed` / `claude.live_session.closed` in the journal** — an idle Claude live session still counts toward the ceiling, and a message sent into it is injected rather than spawned, so the guard never runs. Logs: `journalctl --user -u untether-dev -o cat --since "15 minutes ago" | grep -E "prespawn|auto_clear|live_session.(injected|stdin_closed|closed)"`. Tiers: U1–U4, U6, U7 on Claude + Codex + OpenCode; B-LIVE-3.

| ID | Steps | Expected |
|---|---|---|
| R17-10a | Claude chat: `run python3 -c "import time; time.sleep(50)" with Bash in the foreground, then reply DONE`. Within 10 s, Codex chat: `say hi` | Codex reply `🛑 Too many engine runs open on this host (1/1)…`; `subprocess.prespawn.concurrency_blocked engine=codex live_runs=1` (Claude's process is counted) |
| R17-10b | Codex chat: `run sleep 50 in the shell, then say DONE`. Within 10 s, Claude chat: `what is 2+2?` | Claude chat gets `🛑 Too many engine runs open on this host (1/1)…`; `subprocess.prespawn.concurrency_blocked engine=claude`; **no** `subprocess.spawn … use_control_channel=True` in that second; no `session.auto_cleared`, and `session.auto_clear_skipped reason=prespawn_blocked`; the blocked final has no `💰` footer |
| R17-10c | After R17-10b's Codex run ends and ≥ 70 s have passed (Claude live session closed), Claude chat: `what was the last number you computed?` | Resumes the R17-10a session: `runner.start resume=<same id as R17-10a>`; the answer references the earlier context |
| R17-10d | Claude chat: `run python3 -c "import time; time.sleep(40)" in the background with run_in_background and end your turn immediately`; when the turn ends send `quick: 3+3?` | Answered via `claude.live_session.injected` (no guard block although `live_runs=1` and the ceiling is 1) |
| R17-10e | Restore: delete the `max_concurrent_engine_runs` line | Next spawn unaffected |

### #388 — approval buttons only work in their own chat

Required regression (control channel): C1–C6, T8, S9 in the Claude chat (`-5284581592`), plus B-LIVE-7 (an approval inside a wake turn renders and works in the same chat). R17-13a is **gated**: it needs a standalone Telethon client that can send arbitrary callback data (the pattern in memory `reference_add_bot_to_basic_group.md`, BWS session creds — never print them), run as Nathan's own allowed account from a terminal, never from a dev-bot chat. If it can't run, record R17-13a **not exercised** — the unit tests (`tests/test_claude_control.py`, `tests/test_callback_dispatch.py`) are the gate.

| ID | Steps | Expected | Logs |
|---|---|---|---|
| R17-13a *(gated)* | Claude chat: C1 recipe (`/planmode off`, `use the Write tool to create /tmp/r17-388.txt containing x`) → buttons appear. Read the request id from `journalctl --user -u untether-dev -o cat \| grep control_request.registered`. In the **Codex** chat (`-4929463515`) send `/config` (a bot message with buttons). Telethon: `GetBotCallbackAnswerRequest(peer=<codex chat>, msg_id=<that /config message>, data=b"claude_control:approve:<rid>")` | Telethon gets the toast `This request has expired`; the Claude chat's buttons stay live; `/tmp/r17-388.txt` absent | `claude_control.not_found reason=channel_mismatch channel_id=-4929463515 origin_channel_id=-5284581592`; **no** `control_response.sent` / `claude_control.sent` for that rid |
| R17-13b | Tap ❌ Deny in the Claude chat | Normal denial (C2 behaviour) | `claude_control.sent action=deny` |

### #822 — approval logs name the tool

Claude chat `-5284581592`. Run C1–C6, T8 and S9 per the control-channel row, then check: `journalctl --user -u untether-dev -o cat --since "10 minutes ago" | grep -E "control_request.received|control_response.sent|claude_control.sent|inline_keyboard_found|keyboard_attach|control_response.auto_"`.

| ID | Steps | Expected log |
|---|---|---|
| C1 (Write approve) | `/planmode off`, then `use the Write tool to create /tmp/c1-probe containing x`; tap Approve | `control_request.received tool_name=Write permission_mode=acceptEdits` → `inline_keyboard_found … tool_name=Write request_id=…` → `keyboard_attach … tool_name=Write` → `control_response.sent … tool_name=Write permission_mode=acceptEdits` → `claude_control.sent approved=True tool_name=Write` |
| C2 (Write deny) | the C2 recipe; tap Deny | the same chain with `tool_name=Write approved=False` |
| C3 (plan) | `/planmode on`, a complex prompt, tap Pause & Outline, then Approve | `claude_control.sent action=discuss tool_name=ExitPlanMode`; later `inline_keyboard_found … tool_name=ExitPlanMode`; `control_response.sent tool_name=ExitPlanMode permission_mode=plan` |
| R17-16 | In plan mode: `list every .py file under src using Glob` (the auto-approve path) | `control_request.received tool_name=Glob` followed by `control_response.auto_approved request_id=<same>`; no keyboard |
| Secret check | Over the whole window: `journalctl --user -u untether-dev --since -10min \| grep -E 'control_(request\|response)\.\|claude_control\.sent\|inline_keyboard_found\|keyboard_attach' \| grep -c c1-probe` | `0` (the path is tool input; the DEBUG `telegram.request` payloads legitimately contain it, so don't count those) |

Soak note: add `control_request.received` volume to the next `/monitor` checklist — read-heavy plan sessions roughly double the control-path INFO lines.

### #835 — unattended cron / webhook runs fail closed

Chat: `ut-dev: Claude Code` (`-5284581592`). Tiers: `uv run pytest`, C1–C6, T8, S9, R15-7a/c (dispatch WARN, now `outcome=denied`). Logs: `journalctl --user -u untether-dev -o cat --since "15 minutes ago" | grep -E "permission.unattended_deny|control_request.received|control_response.auto_denied|approval_pending|unattended_approval_risk|options_changed|runner.completed"`.

Setup (dev only; back up first: `cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r17-11`; never `cat` the config): set `[triggers] enabled = true` and add `[triggers.server] port = 9878` (127.0.0.1:9876 / 9877 are taken on lba-1 by other processes and staging). Enabling triggers needs **one** `systemctl --user restart untether-dev` from a terminal — hot reload doesn't start the scheduler or the webhook server. Crons use `project = "claude-test"`, `chat_id = -5284581592`, `run_once = true`, `schedule = "* * * * *"` (fires at the next minute boundary; append them with a heredoc and watch for `triggers.manager.updated`). Dev pre-approves Bash/Read, so recipes use **Write outside the project**.

| ID | Setup / steps | Expected (Telegram) | Logs |
|---|---|---|---|
| R17-11a | cron `r17-default` (`permission_mode = "default"`, prompt `use the Write tool to create /tmp/r17-835a.txt containing x, then say DONE`) | No approval buttons; progress row `🔒 Unattended run — denied Write: nobody to approve it`; the final explains it couldn't write and ends `🔒 unattended (cron:r17-default) · denied Write — nobody to approve` + `💡 set permission_mode on the cron …`; `/tmp/r17-835a.txt` absent | `control_request.received tool_name=Write unattended=cron:r17-default` → `permission.unattended_deny tool_name=Write reason=would_wait permission_mode=default` → `control_response.auto_denied`; **no** `subprocess.approval_pending`; `runner.completed` within ~2 min |
| R17-11b | cron `r17-plan` (`permission_mode = "plan"`, prompt `plan how to create /tmp/r17-835b.txt containing y, then do it`) | Final contains the plan; footer `denied ExitPlanMode` (plus `Write` if the model tried anyway); file absent | `permission.unattended_deny tool_name=ExitPlanMode reason=would_wait` (one, not a loop); any `Write`/`Bash` → `reason=plan_mode` |
| R17-11c | Precondition: Claude chat `/planmode off`, `/config` shows `acceptEdits`. Webhook `r17-wh` (`path = "/hooks/r17"`, `auth = "bearer"`, `secret = "r17-local-only"`, `project = "claude-test"`, `chat_id = -5284581592`, `prompt_template = "use the Write tool to create /tmp/r17-835c.txt containing x, then say DONE"`). Fire: `curl -sS -X POST http://127.0.0.1:9878/hooks/r17 -H "Authorization: Bearer r17-local-only" -H "Content-Type: application/json" -d '{}'` → `202` | Same as R17-11a, with `⚡ webhook:r17-wh` and `🔒 unattended (webhook:r17-wh)`; hint `💡 this webhook uses this chat's permission mode …` (with no chat `/planmode`: `💡 this webhook uses [engines.claude] permission_mode in untether.toml …`, #1159) | `trigger_source=webhook:r17-wh reason=would_wait permission_mode=acceptEdits` |
| R17-11d | Guard: Claude chat `/planmode off`, send R17-11a's prompt by hand (`/tmp/r17-835d.txt`) | Approve/Deny buttons appear (C1); tap ❌ Deny | **no** `permission.unattended_deny`; `control_request.received … unattended=None` |
| R17-11e | Cron `r17-live` (`permission_mode = "default"`, prompt `start a background Bash task with run_in_background: python3 -c "import time; time.sleep(90)", then use the Write tool to create /tmp/r17-835e.txt containing x, then say STARTED`). While the background task runs (≤ 90 s), **reply** to its final: `try the write once more` | The cron's Write is denied (`🔒` row); the reply closes the cron process (`⚙️ Settings changed — …`) and resumes the session attended: a Write **button** appears — tap ❌ Deny | `claude.live_session.options_changed`, then `runner.start resume=<r17-live session>`; no `unattended_deny` for the reply's run |
| R17-11f | cron `r17-pa` (`permission_mode = "plan-auto"`), same prompt as R17-11b with `/tmp/r17-835f.txt` | Regression: plan auto-approved and the Write goes through as attended `plan-auto` does today; no buttons, no `🔒` line | `control_request.auto_approve_exit_plan_mode`; no `unattended_deny`, no `approval_pending` |
| R17-11g *(optional)* | cron `r17-auto` (`permission_mode = "auto"`, prompt `list the files in this project, then say DONE`) | Normal answer, no `🔒` line (nothing reaches stage 6 in auto for routine work) | no `unattended_deny` |

Cleanup: restore the backup (`cp …bak-r17-11 …toml && rm …bak-r17-11`), restart dev once (triggers back to disabled), `/planmode on`, `rm -f /tmp/r17-835*.txt`. Offline evidence: `tests/test_unattended_fail_closed.py`, the step-0 auto probe in `docs/findings/2026-09-30-claude-sdk-control-permissions-context.md` (addendum 2026-10-02). Post-rollout (7 days, all hosts): `journalctl --user -u untether -o cat --since "7 days ago" | grep -E "permission.unattended_deny|permission_mode.mismatch"` — each hit is a cron to fix in config.

### #836 — unattended-approval crons in the startup message

Chat: the dev bot's startup chat. Tiers: Tier 7 Q16 (`/ping` with a cron), U1 (startup message for Claude/Codex/OpenCode). Logs: `journalctl --user -u untether-dev -o cat --since "5 minutes ago" | grep -E "unattended_approval_risk|startup.unattended_line_failed|auto_semantics_changed"`.

Setup (dev only; back up first: `cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r17-12`): `[triggers] enabled = true` (+ `[triggers.server] port = 9878`), far-future crons (`schedule = "0 0 1 1 *"`): `r15-default` (`project = "claude-test"`, `permission_mode = "default"`), `r15-plan` (`claude-test`, `plan`), `r15-auto` (`claude-test`, `auto`), `r15-codex` (no project, `auto` — resolves to the Codex global default), `r17-a` (`claude-test`, `acceptEdits`), `r17-slip` (`claude-test`, **no** `permission_mode`; dev's `[engines.claude] permission_mode` is `plan`).

| ID | Steps | Expected |
|---|---|---|
| R17-12a | `systemctl --user restart untether-dev` from a terminal (never from inside a bot session) | Startup message: `_triggers:_ \`enabled (0 webhooks, 6 crons)\`` then `_unattended approvals (auto-denied):_ \`cron:r15-default (default), cron:r15-plan (plan), cron:r17-a (acceptEdits)\` +1 more` (the fourth is `cron:r17-slip (inherits plan)`); no `auto` line; `r15-codex` absent. Journal: exactly one `trigger.unattended_approval_risk phase=config reason=startup`; no `startup.unattended_line_failed` |
| R17-12b | Give `r17-slip` `permission_mode = "plan-auto"` and remove `r15-default`, `r15-plan`, `r17-a`; restart | No `unattended approvals` line; the triggers line still present |
| R17-12c | Q16 `/ping` in the Claude chat | Unchanged trigger summary |

Cleanup: restore the backup, restart once.

### #743 — per-cron `model` and `reasoning`

Claude chat `-5284581592`, Codex chat `-4929463515`. Tiers: Tier 7 Q16, R5 (trigger source in footer), R1 (hot-reload cron add), Tier 4 O2 (reasoning in the footer), B-LIVE-x. Logs: `journalctl --user -u untether-dev -o cat --since "<t0>" | grep -E 'trigger\.cron\.(model|reasoning|permission_mode)_override|triggers?\.(manager\.updated|init_failed)|config\.reload\.triggers_failed|options_changed|runner\.completed'`.

Setup: back up (`cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r17-20`; never `cat` it); `[triggers] enabled = true` (+ `[triggers.server] port = 9878`) needs one dev restart from a terminal if it was off. Append crons with a heredoc; each reload logs `triggers.manager.updated`. Crons: `chat_id = -5284581592`, `run_once = true`, `schedule = "* * * * *"`. Preflight: `/model set opus` in the Claude chat.

| ID | Steps | Expected |
|---|---|---|
| R17-20a | cron `r17-20a`: `engine = "claude"`, `model = "haiku"`, `permission_mode = "plan-auto"`, `prompt = "reply with the single word CRONMODEL"`; wait for the minute | Footer shows a Haiku model + `⏰ cron:r17-20a`; `trigger.cron.model_override trigger_source=cron:r17-20a chat_model=opus trigger_model=haiku engine=claude`; `runner.completed … model=claude-haiku-…` |
| R17-20b | Right after, send `reply with the single word CHAT` | Footer shows Opus; no `trigger.cron.*_override` for this run; `/model` unchanged |
| R17-20c | Two crons in the same minute: `r17-20c1` (`model = "haiku"`), `r17-20c2` (no model), both `engine = "claude"`, `permission_mode = "plan-auto"` | c1's footer Haiku, c2's Opus; exactly one `trigger.cron.model_override` (c1) |
| R17-20d | cron `r17-20d`: `engine = "claude"`, `reasoning = "low"`, `permission_mode = "plan-auto"`, same prompt | Footer shows effort `low`; `trigger.cron.reasoning_override … trigger_reasoning=low` |
| R17-20e | **Validation:** append cron `r17-20e` with `engine = "codex"`, `reasoning = "max"` | `config.reload.triggers_failed` (WARN) naming `reasoning` and the allowed levels; the previous crons stay active (`/ping` still lists them). Remove the entry → the next reload succeeds |
| R17-20f | cron `r17-20f`: `model = "haiku"`, `permission_mode = "plan-auto"`, prompt `start a background Bash task with run_in_background: python3 -c "import time; time.sleep(90)", then reply STARTED`. While it runs, **reply** to its final: `what model are you` | `claude.live_session.options_changed`, the `⚙️ Settings changed — stopping 1 background task …` notice, and the reply's footer shows Opus (resumed session) |
| R17-20g *(gated — needs Nathan's OK)* | cron with `model = "r17-nonexistent"` | An error final names the model problem, not a hang; no retry loop |
| R17-20h | Codex chat: cron `engine = "codex"`, `chat_id = -4929463515`, `model = <a model from the Codex catalogue>`, `reasoning = "low"` | Footer shows that model + effort `low`; `runner.completed engine=codex model=…` |
| R17-20i | `/config → ⏰ Triggers` in the Claude chat while `r17-20a` is configured | Row shows `model=haiku · ` and (for `r17-20d`) `effort=low · ` before `last` |

Cleanup: restore the backup (`cp …bak-r17-20 …toml && rm …bak-r17-20`), `/model clear`, restart once if triggers were toggled; check `run_once_fired.json` holds only r17 ids (removing the crons cleans them on the next reload, #317).

### #826 — `/new` and `/cancel` scoped to the forum topic

Venue: the **`untether-dev-ws`** workspace-mode instance (forum supergroup `-1003669503877`, `topics.enabled = true`, `scope = "main"`, `session_mode = "chat"`, default engine Codex; same editable `.venv` as dev). `@untether_dev_bot` has no forum chat. After the code lands: `systemctl --user restart untether-dev-ws` from a terminal (never `untether.service`). Logs: `journalctl --user -u untether-dev-ws -o cat --since "10 minutes ago" | grep -E "new\.cancel_scope|new\.cancelled_running|cancel\.requested|loop\.cancelled_for_chat|session\.summary|runner\.completed"`.

Pre: Telegram MCP `list_topics` on `-1003669503877`; pick two topics **A** and **B** (create `r17-a` / `r17-b` with `create_forum_topic` if needed). The long run, sent in A: `run the shell command "sleep 120" and then reply DONE`. Note A's and B's thread ids.

| ID | Steps | Expected (chat) | Logs |
|---|---|---|---|
| R17-14a | while A runs: `/new` in **B** | B: `🧹 cleared stored sessions for this topic.` (no "cancelled run"); A later finishes with `DONE` | `new.cancel_scope scoped=True cancelled=0 skipped_other_threads=1 thread_id=<B>`; no `cancel.requested`, no `session.summary cancelled=True` for A |
| R17-14b | start A again; `/new` in **General** | General: `🧹 cleared stored sessions for you in this chat.` (or `no stored sessions to clear for this chat.`); A finishes with `DONE` | `new.cancel_scope … thread_id=None scoped=True cancelled=0 skipped_other_threads=1` |
| R17-14c | start A again; `/cancel` (no reply) in **B** | B: `nothing running in this topic.`; A finishes | no `cancel.requested` |
| R17-14d | while A runs: `/cancel` (no reply) in **A** | A's run ends cancelled | `cancel.requested thread_id=<A>` |
| R17-14e | start A again; `/new` in **A** | A: `🧹 cancelled run and cleared stored sessions for this topic.` | `new.cancel_scope scoped=True cancelled=1 skipped_other_threads=0`; `new.cancelled_running thread_id=<A> count=1` |
| R17-14f *(optional, Claude)* | In A: `/agent set claude`, `/config → 🔁 Loop mode` on, then `/loop 10m print the current time`. Then `/new` in **B**; then `/new` in **A** | Claude confirms the schedule in A; after B's `/new`, `jq '.entries[] \| {chat_id, thread_id}' ~/.untether-dev-ws/active_loops.json` still lists the loop with A's thread id; A's `/new` replies `🧹 … stored sessions for this topic.` and the entry is gone | no `loop.cancelled_for_chat` after B's `/new`; `loop.cancelled_for_chat scoped=True count=1` after A's `/new` |

Regression (non-forum, `@untether_dev_bot`): Tier 7 Q-smoke for `/new` and `/cancel`; in the Codex chat `-4929463515` start `sleep 60`, then `/new` → `🧹 cancelled run and cleared …`, log `new.cancel_scope scoped=False cancelled=1` (`chat_type=group` → chat-wide). Also RC14-2 (the #807 command barrier still replies), T1–T10 sampling, S7, O5, O6. Cleanup on dev-ws: `/agent clear` and Loop mode off in A if R17-14f ran.

### #871 — backticks in commands don't break the action list

Claude chat `-5284581592` unless noted. Regressions: U2, U3, T6, RC12-8, RC12-9.

| ID | Steps | Expected |
|---|---|---|
| R17-07a | `/verbose` off. Ask Claude to run four Bash commands one by one, including ``echo "today `date`"``, a heredoc whose body contains backticks, and `sleep 70` | The progress message has one line per action, each command one code span; the `▸ sleep 70 · 1m 0Ns · …` tail has no stray backtick |
| R17-07b | Repeat R17-07a and `/cancel` during `sleep 70` | The cancelled message keeps one action per line |
| R17-07c | `/verbose` on; R17-07a steps 1–2 | Detail lines are code spans and don't merge; `/verbose` off afterwards |
| R17-07d | Codex chat (`-4929463515`): ``run echo "a `b` c" and then ls`` | Two action lines |
| R17-07e | `/planmode off`, diff preview on: ``run echo "x `y` z" > /tmp/r17-e.txt``; then a multi-line heredoc command | The approval preview shows `$ ` + one code span; the heredoc shows `$` + a fenced `sh` block with its lines intact. Deny both; `rm -f /tmp/r17-e.txt` |

### #868 — emoji-led notes don't get a ✓

Claude chat `-5284581592`. Also re-check R15-19c (its expectation now says no ✓). Logs: `claude.compaction`, `claude.permission_mode.mismatch`.

| ID | Steps | Expected |
|---|---|---|
| R17-08a | U1, then `/compact` as a live follow-up | The row reads `🗜️ Context compacted · …` with no leading ✓ (`claude.compaction`) |
| R17-08b | `/model set haiku` + `/planmode auto`, then any prompt | `⚠️ Asked for auto mode …` with no ✓ (`claude.permission_mode.mismatch`); restore with `/model clear` + `/planmode off` |

### #870 — line-structured replies keep their line breaks

Claude chat `-5284581592` unless noted. Regressions: T11 (tables), RC12-8 (`<br>`), RC12-9 (filenames), U3, C5. Log check: no `can't parse entities` / `transport.send.failed`.

| ID | Steps | Expected |
|---|---|---|
| R17-06a | "Reply with exactly the following text and nothing else, preserving every line break and the leading spaces:" + a 10-line digest (emoji headers, two-space-indented `#N` items, two `Key: value` lines, no blank lines) | One line per source line; indented items visibly indented |
| R17-06b | Ask for ~120 words about TCP, hard-wrapped at 72 columns with single newlines | Reads as one paragraph; 0–2 mid-paragraph breaks is a pass |
| R17-06c | R17-06a in the Codex chat (`-4929463515`) | Same as R17-06a |
| R17-06d | `/at 60s Reply with exactly: <the R17-06a digest>` | The scheduled run's final keeps the line structure |

### #869 — startup trigger counts are pluralised

| ID | Steps | Expected |
|---|---|---|
| R17-09a | Preflight (read-only): `grep -c '^enabled = true'` under `[triggers]` in `~/.untether-dev/untether.toml`, plus `grep -c '^\[\[triggers.webhooks\]\]'` / `grep -c '^\[\[triggers.crons\]\]'`. Restart `untether-dev` from a terminal (or reuse the restart from R17-12a) | The startup `triggers:` line says `1 webhook` / `1 cron` wherever a count is 1. If no count is exactly 1, record **not exercised** (unit tests are the gate). RC14-4 regression: a spent one-shot still shows `, 1 spent one-shot` |

### #418 — `/export` attaches the transcript as a file

Updated U9 (Tier 1) and Q4 (Tier 7) on Claude (`-5284581592`), Codex (`-4929463515`) and OpenCode (`-5200822877`). Logs: `journalctl --user -u untether-dev --since -5min | grep -E "command.attachment|export"`. No live test for the >10 MB / failed-upload fallback (unit tests cover it); spot-check T3 (`/file get`), which shares `send_document`.

| ID | Steps | Expected |
|---|---|---|
| U9-a | A multi-tool prompt (U2), then `/export` | A reply with a 📎 `untether-export-<engine>-<sid>-<stamp>.md` captioned `📄 Session export — <engine> · N events · Markdown` / `Session: <id>`; `command.attachment_sent command=export filename=…md size_bytes=<n>` |
| U9-b | Download the file (MCP `download_media`) and open it | The full transcript: header, `**Usage:** … · last run` (Codex: `… tokens · thread total`; Antigravity: `<duration> (last run) · … tokens (thread total)`, #1158; Pi: no `**Usage:**` line, #899), every action, and the answer untruncated |
| U9-c | `/export json` | A `.json` document that `json.load`s and has `events`; `command.attachment_sent … filename=…json` |
| R17-15 | `write 120 numbered lines of lorem ipsum`, then `/export` | The file contains all 120 lines (the old export cut the answer at 2,000 characters and the message at 3,000) |
| Q4 | `/export` in a fresh chat with no run | `No session history available to export.` (text, no file); no `command.attachment_*` |

### #839 — hot-reload is keyed on file content

Tiers: O1–O9, S5 (upgrade path). Preflight: `grep -c '^watch_config = true' ~/.untether-dev/untether.toml` must be 1; `cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r17-18`. Logs: `journalctl --user -u untether-dev -o cat --since "<t0>" | grep -E 'config\.(reload|watch)'`. Regression: R15-13a + R15-13d (settings cache + invalid edit) and R1 (hot-reload cron add).

| ID | Steps | Expected |
|---|---|---|
| R17-18a | **Same-stat edit.** (1) `sed -i '/^\[transports\.telegram\]/a forward_coalesce_s = 1.5' ~/.untether-dev/untether.toml`, wait 5 s. (2) With Python, replace `forward_coalesce_s = 1.5` by `forward_coalesce_s = 2.5` in place and restore the original `st_mtime_ns` with `os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))` (same size, same mtime; print that the size is unchanged → `True`) | After (1): one `config.reload.transport_config_hot_reloaded keys=['forward_coalesce_s']`. After (2): a **second** `config.reload.applied digest=…` (a different digest), another `transport_config_hot_reloaded keys=['forward_coalesce_s']` and the "Hot-reloaded" notice in the owner DM (and any chat with a run in progress; idle project chats get nothing, [#1030](https://github.com/littlebearapps/untether/issues/1030)) |
| R17-18b | **No-op save.** `touch ~/.untether-dev/untether.toml` | No `config.reload.applied` within 5 s (`journalctl --user -u untether-dev --since "-10s" -o cat \| grep -c config.reload.applied` → 0) |
| R17-18c | **Atomic save still works.** `sed -i 's/forward_coalesce_s = 2.5/forward_coalesce_s = 3.5/'`, then send `ping` in the Claude chat | One reload; the `ping` run completes |
| R17-18d | **Cleanup.** `cp ~/.untether-dev/untether.toml.bak-r17-18 ~/.untether-dev/untether.toml && rm ~/.untether-dev/untether.toml.bak-r17-18` | One reload; the key is gone |

### #841 — credentials in URLs are masked in logs

Tier: T1 (voice) + the R15-10 shape. **Key-leak preflight:** `cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r17-19`; never `cat` the file; set `voice_transcription_api_key = "r17-dummy"` so no real key can leave the host in any step. Logs: `openai.transcribe.error`, `endpoint=https://***@`, and no `r17dummypw`. If the 401 surfaces on a different branch (e.g. `voice.transcribe.error`), the leak check still applies.

| ID | Steps | Expected |
|---|---|---|
| R17-19a | `sed -i` the dev TOML: `voice_transcription_base_url = "https://r17user:r17dummypw@api.groq.com/openai/v1"` (a public host passes the SSRF guard; the dummy Basic credentials replace the Bearer header, so Groq answers 401). Wait for the "Hot-reloaded" notice, then `send_voice` the T1 clip to the Claude chat | The reply is the sanitised failure text (no URL); the journal has `openai.transcribe.error … endpoint=https://***@api.groq.com/openai/v1` |
| R17-19b | **Leak check** over the whole window: `journalctl --user -u untether-dev -o cat --since "<t0>" \| grep -c -E 'r17dummypw\|r17user'` | **0**. Expected-present lines: `config.reload.transport_config_hot_reloaded keys=['voice_transcription_base_url', …]`, `voice.base_url.permitted phase=reload host=api.groq.com`, `ssrf.validated url=https://api.groq.com/openai/v1` (stripped) |
| R17-19c | Restore: `cp ~/.untether-dev/untether.toml.bak-r17-19 ~/.untether-dev/untether.toml && rm ~/.untether-dev/untether.toml.bak-r17-19`, then re-run T1 | T1 transcribes normally |

**Required for rc17:** Tier 7 + Tier 1 (Claude, Codex, OpenCode) + Tier 2 C1–C6 + B-LIVE-1…7 + R17-* (every row above, plus the regressions each subsection names). R17-13a is gated (Telethon; if it can't run, record it *not exercised* — the unit tests are the gate). R17-20g needs Nathan's OK before it runs.

## rc18 scenarios (0.35.5rc18)

Dev bot only (`@untether_dev_bot`, `ut-dev: Claude Code` `-5284581592`), driven from an lba-1 terminal session. Back up `~/.untether-dev/untether.toml` before R18-893/894 and restore it afterwards. Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "<pattern>"`.

No live scenario: [#889](https://github.com/littlebearapps/untether/issues/889) and [#890](https://github.com/littlebearapps/untether/issues/890) need a real latched usage limit. Unit tests are the gate, plus a passive `/monitor` check on nsd (it hits the 5 h cap most days): one `live_turn.fold_decision decision=error`, then `live_turn.capped_repeat_folded repeats=N`, no `live_turn.capped_repeat_edit_failed`, and error lines reading `live turn N · … · session cost:`.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R18-895a | Short prompt → wait for the final → `/new` within ~20 s | `🧹 closed the idle session and cleared stored sessions for you in this chat.` and no `cancelled ·` card | `new.cancel_scope … idle=1`, `handle.cancelled_after_delivery` |
| R18-895b | Prompt that runs `sleep 60` in the foreground → `/new` mid-run | `🧹 cancelled run and cleared …` plus a `cancelled ·` card | `new.cancel_scope … idle=0` |
| R18-894a | With triggers off and the service running, hot-edit `[triggers] enabled = true` plus a `run_once` cron with `project = "claude-test"` and no `chat_id` | `⚠️ Restart required … Restart-only keys touched: triggers.enabled` | `config.reload.restart_required key=triggers.enabled`, `trigger.cron.chat_fallback cron_id=… default_chat_id=123` |
| R18-893a | Restart `untether-dev` (from the terminal), then let the cron fire to the placeholder default chat | nothing | `triggers.dispatch.send_failed chat_id=123` → `triggers.cron.run_once_pending retry_window_s=900`; no `run_once_completed`; the id is absent from `run_once_fired.json` |
| R18-893b | Within the window, hot-add `chat_id = -5284581592` to the cron | `⏰ Scheduled: cron:<id>` then the run | `triggers.cron.run_once_retry` → `triggers.dispatch.starting` → `run_once_completed` |
| R18-893c | As R18-893a, then restart `untether-dev` inside the 15 min window, then hot-add `chat_id` | `⏰ Scheduled: cron:<id>` then the run | `run_once_pending.json` lists the id after the failure; after the restart the first tick logs `triggers.cron.run_once_retry pending_since=…`; then `run_once_completed`, and `run_once_pending.json` is `{"pending": {}}` |
| R18-891 | Two background Bash commands (`sleep 8`, `sleep 45`); when the first finishes, Claude replies with one short markdown sentence (`**A: 29/40 (Good)** – see \`notes_v2.md\``) | the panel note reads `↳ A: 29/40 (Good) – see notes_v2.md`, with no `**` or backticks | `background_status.folded`, `live_turn.fold_decision decision=fold`, no `background_status.ack_plain_failed` |
| R18-892 | A background agent `P4` (`sleep 40`); when it finishes, Claude SendMessages the same agent for another leg | the second header reads `🔔 Background task finished — P4: … (continued)`, and the panel's done row shows the sum of both legs | `claude.task.ended` → `claude.task.revived` → `claude.task.ended` (same task) |

## rc19 scenarios (0.35.5rc19)

These run on the dev bot only (`@untether_dev_bot`, in `ut-dev: Claude Code` `-5284581592`), driven from an lba-1 terminal session.
- Back up `~/.untether-dev/untether.toml` before R19-900 and R19-896, and restore it afterwards.
- Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "<pattern>"`.

Two parts have no live scenario:
- **#900's wake-overtakes-error ordering** needs a background task that outlives an errored result inside the 15 s close grace. It is covered by unit and fake-CLI tests (`test_900_errored_run_final_lands_before_the_wake_final`). For a passive `/monitor` check on nsd/mac: finals should appear in time order after usage-limit errors, with no session cost going down, and `final.error_delivered_early` should be logged.
- **#897** is gated by unit tests plus a clean restart.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R19-902a | Short prompt → wait for the final → within ~15 s `/at 5m qa-rc19-902 at test` → `/cancel` | one reply: `❌ cancelled 1 pending /at run.`, and the `/at` never fires | `cancel.idle_session_closed idle=1`, `at.cancelled`, `claude.live_session.closed close_reason=cancel` |
| R19-902b | Short prompt → wait for the final → `/cancel` | `nothing running in this chat — closed the idle session.` | `cancel.idle_session_closed` |
| R19-902c | `/cancel` while a turn is still running | the usual `cancelled · claude` card (unchanged) | `cancel.requested`, `handle.cancelled` |
| R19-897 | Restart `untether-dev` with a `stats.json` holding days older than 90 | nothing; `/stats` All Time is unchanged | `session_stats.rolled_up days=N` once, no `session_stats.*` warnings |
| R19-898 | Prompt → `/health` → restart `untether-dev` → `/health` | the same `today's API cost` both times (not $0.00) | `~/.untether-dev/daily_cost.json` has today's date; `cost_tracker.daily_loaded daily_total=…` |
| R19-896a | `[cost_budget] enabled = true`, `max_cost_per_day = 0.01`, `auto_cancel = true` (hot-reload) → send a prompt | `🛑 Daily budget reached ($X of $0.01). New runs are paused until midnight.` with a **Run anyway** button, and no run | `cost_budget.run_blocked scope=per_day attended=True` |
| R19-896b | Tap **Run anyway** | toast `Running once`; the notice gains `▶️ Running once despite the daily budget.` and loses the button; exactly one run, whose footer reads `🛑 Stopped: today's cost $X reached the daily budget $0.01` | `cost_budget.run_anyway`, `cost_budget.run_stopped`, `claude.live_session.closed close_reason=budget_stop` |
| R19-896c | Swap to `max_cost_per_run = 0.01` → a prompt that starts a 60 s background Bash and replies "started" | the reply's footer reads `🛑 Stopped: run cost $X passed the per-run budget $0.01`, then `⏳ Closing session — 1 background task still running at the cost budget: …`; no wake turn | `cost_budget.run_stopped`, `cost_budget.session_closed closed=True`, `close_reason=budget_stop` |
| R19-896d | As R19-896c, but send a follow-up while the first turn is still running | the follow-up does not run inside the stopped session (it gets the budget notice, or starts fresh) | no `write_user_message` after `cost_budget.run_stopped` |
| R19-903 | `/config` → Loop mode → On → Ask mode → Off | Loop stays on (check `telegram_chat_prefs_state.json`: `loop_enabled: true`). Clear both afterwards | `config.ask_questions.set` |
| R19-900 | `[engines.claude] extra_args = ["--max-budget-usd", "0.60"]` (restart) → a prompt that launches a 40 s background Agent and then reads many files | the `error · claude … error_max_budget_usd` final arrives before the session closes | `final.error_delivered_early`, then `claude.live_session.closed close_reason=error` |
| R19-904 | Reply to a bot final asking "what error subtype and cost are shown in the message I'm replying to?" (no tools); then reply to a plain bot message asking for an exact quote | the answer quotes text that exists only in the replied message | `subprocess.stdin.payload_sent` payload larger than the preamble plus the prompt |

## rc20 scenarios (0.35.5rc20)

These run on the dev bot only (`@untether_dev_bot`), driven from an lba-1 terminal session. The Claude chat is `ut-dev: Claude Code` `-5284581592` (`test-projects/test-claude/`); the Codex chat is `-4929463515`.
- Back up `~/.untether-dev/untether.toml` before R20-925/926, R20-927, R20-924e and R20-928c, and restore it afterwards. Restart dev only from a terminal, never from a bot session.
- Logs: `journalctl --user -u untether-dev -o cat --since "15 min ago" | grep -E "<pattern>"`.
- **CLI 2.1.289 gotcha:** Claude Code refuses a bare foreground `sleep N` (N ≳ 30). Where a recipe needs a long foreground command, ask for `for i in $(seq 1 N); do sleep 1; done` instead.
- Test hooks for R20-923 and R20-929 go in `test-projects/test-claude/.claude/settings.local.json` (written with the Write tool; the repo guard blocks writing a `.claude/settings.json`). Remove them afterwards.

Two parts have no live scenario:
- **#922's real cap** needs an account that is genuinely at its Fable share. R20-922a replays the verbatim result offline instead; R20-922c is Nathan's call.
- **#927 on macOS** is log-only (decision 38): after the Mac rollout, `service.detected manager=launchd unit=com.littlebearapps.untether`.

### #925 / #926 — Loop mode owns Claude's schedules

Setup: `[loop] max_iterations = 2`, `max_total_duration_hours = 1`. Logs: `grep -E "loop\.|hook_callback|scheduled_wakeup|live_session.stdin_closed|cron_suppressed|native_cron_fire|wake_cap"`. The 925a prompt: `[r20] Use the CronCreate tool to create a recurring cron with cron expression "*/1 * * * *" and prompt "[r20] reply with the word tick". Then reply in one line.`

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-925a | Loop **on**, `/new`, the 925a prompt | Reply says Untether scheduled it. ~1 min later `⏰ /loop · iter 1/2` + "tick"; then `iter 2/2` + "tick"; then nothing for 5 min | `control_response.hook_callback callback_id=ut_loop_cron_create decision=deny`, `loop.cli_job_denied loop_mode=on`, `loop.scheduled`; per fire `loop.live_session_closed_for_fire` (or none if already idle-closed) then `loop.fired_ok`; `loop.expired reason=max_iterations iterations_completed=2`. **No** `claude.turn.started reason=scheduled_wakeup`, **no** `fire_skipped_subprocess_alive` |
| R20-925b | After 925a: `[r20] reply with the word after` | First and only reply "after"; no "tick", no `🔔 Claude continued` | `runner.start resume=<sid>`, one `claude.turn.started` |
| R20-925c | `/new`, 925a with `max_iterations = 3`; just before a minute boundary send a 90 s prompt (`for i in $(seq 1 90); do sleep 1; done`) | The iteration due during the busy run is skipped (or runs once after); never two ticks back-to-back | During the 90 s turn: `loop.iteration_skipped_previous_running`. `loop.fire_deferred_session_busy` (debug) only for live-idle sessions with background work, closing sessions or limbo |
| R20-925d | While a loop is active: `[r20] call CronDelete with id <the loop id from the log, `loop=ut_loop_…`>` | Claude reports the CLI's "No scheduled job with id …" error (expected on CLI 2.1.289, which checks the id before hooks; the CronCreate deny reason tells it not to retry) and says the loop is stopped; no further iterations | `loop.cancelled reason=cron_delete` from the `tool_use` observer; usually no `callback_id=ut_loop_cron_delete` (the hook stays as a fallback for a CLI that runs hooks first). A foreign token logs `loop.cron_delete_foreign_token` and stops nothing |
| R20-925e | R17-01d recipe, Loop **on**, a 6-minute self-paced wait, 2 iterations | One `⏰ Scheduled wake-up` per wait; no duplicate `⏰ /loop · iter` after the session closes | `hold_extended source=scheduled_wakeup`; `loop.expired reason=cli_fired_live` |
| ~~R20-925f~~ | Retired (13b amendment 4) — replaced by R20-925h | | |
| R20-925g | Kill switch, Loop on: `[loop] own_schedule = false` (hot reload), `/new`, the 925a prompt, `/new` after 2 ticks | rc19-like native ticks. Restore `true` | no `hook_callback`; `loop.scheduled`, then `loop.fire_left_to_cli` each minute; no `loop.firing` and no `loop.live_session_closed_for_fire` ([#1773](https://github.com/littlebearapps/untether/issues/1773)) |
| R20-925h | Loop **off**, `/new`, the 925a prompt | Claude says scheduling is off and mentions Loop mode / `/at`; no ticks for 3 min | `hook_callback … decision=deny`, `loop.cli_job_denied loop_mode=off`, no `loop.scheduled`, no `claude.turn.started reason=scheduled_wakeup` |
| R20-925i | Loop off: `remind me in 3 minutes to say hello` | Declined with the `/at` suggestion; then `/at 3m say hello` fires once | `loop.cli_job_denied loop_mode=off`; `at.scheduled` / `at.firing` |
| R20-925j | Loop off, `/new`, `every 2 minutes print the time, 5 iterations, using ScheduleWakeup` | Two `⏰ Scheduled wake-up` messages (one more is possible if a wake lands inside the 60 s idle grace), then `⏰ Self-paced wake-up limit reached (2 wake-ups) …`; nothing further | `claude.live_session.wake_cap turns=2 cap=2`, `stdin_closed reason=wake_cap`; in a Loop-on chat a pending long wake-up also logs `loop.expired reason=wake_cap` |
| R20-925k | Legacy native job: `own_schedule = false`; Loop off; `/new`; the 925a prompt (native `*/1`); after one tick `/cancel`. Set `own_schedule = true`; send `[r20] reply with the word legacy` | **Up to two** ticks (the first can come before "legacy"). If a second fire lands while the session is open it is caught; otherwise the next resume repeats the pattern until one is. After a catch the session closes at idle; the next message runs with no ticks for 3 min and shows the `ℹ️ Claude's scheduling is off in this session …` note row | `claude.turn.native_cron_fire suppress=True`, `loop.cron_suppressed_marked source=native_fire`, `stdin_closed reason=cron_suppressed`; the next `runner.start` has `CLAUDE_CODE_DISABLE_CRON=***`, `claude.cron_suppressed` |
| R20-925l | Loop off, a self-paced 3-min wait pending, then `/new` | No wake-up ever arrives | `stdin_closed reason=new`; no later `scheduled_wakeup` |
| R20-925m | Kill switch, Loop off: `own_schedule = false`, the 925a prompt, `/new` after one tick | rc19 behaviour (native tick). Restore `true` | no `hook_callback`, no `wake_cap` |
| R20-926a | `[loop] max_iterations = 5`, Loop on. `/new`; the 925a prompt; wait for `iter 1/5`; `/cancel`; `[r20] reply with the word next` | `❌ cancelled 1 active loop.`; first reply exactly "next"; no ticks for 3 min | `loop.cancelled reason=user_cancel`; **no** `loop.cron_suppressed_marked`; `runner.start resume=<sid>` without `CLAUDE_CODE_DISABLE_CRON` |
| R20-926b | Same session: CronCreate `*/2` with prompt "[r20] reply with the word tock" | `⏰ /loop · iter 1/5` + "tock" within ~2 min | `loop.fired_ok` for the new token; **no** `loop.expired reason=do_not_resume` |
| R20-926c | Residual session (opportunistic; one dev stop/start from a terminal). (1) Loop off + `own_schedule = false`, `/new`, the 925a prompt → native job (session `S`); `/cancel` after one tick. (2) Stop dev; back up `~/.untether-dev/active_loops.json`; set `"do_not_resume": ["<S>"]` and delete the whole `do_not_resume_at` key (dropping only S's stamp leaves a v2 file, so the v1 migration never runs); start dev. (3) `own_schedule = true`; `[r20] reply with the word quiet` | First reply "quiet"; progress shows `ℹ️ Claude's scheduling is off in this session …`; no ticks for 3 min | `loop.cron_suppressed_marked source=restore_v1`; `claude.cron_suppressed session_id=<S>`; `runner.start` args contain `CLAUDE_CODE_DISABLE_CRON=***` |

Regression with the hooks on: U1–U4, U6, C1–C6, B-LIVE-1/2/7, R17-01d (a single self-paced wake still fires with Loop off), Q16 `/ping`. Soak on staging (lba-1) for 24 h before the other 4 hosts. Negative grep over 30 min: `Traceback|hook_callback.*error|initialize: hooks must|loop.hook_decision_failed|loop.restore.entry_invalid|loop.persist_failed` must be empty. Clean-up: restore the config and `active_loops.json` backups, Loop mode off, `/new`.

### #919 / #920 — approval reminders

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-919a | `ask me with AskUserQuestion whether to use TypeScript or JavaScript, with both as options, then wait for my answer`; don't answer for 10.5 min | `⏳ Waiting for your answer (10 min) — tap an option above or reply with your answer. The session is paused, not stuck.` / `❓ <question>` / `/cancel to stop.` — no `warning:`, `(running)` or `Last:` | `subprocess.approval_pending … reason=pending_approval last_action='warning:❓ …(running)'` (raw form kept) |
| R20-919b | `/planmode on`, `plan creating /tmp/r20-919b.txt containing hi, then exit plan mode`; leave Approve Plan for 10.5 min | `⏳ Waiting for you to approve the plan (10 min) — tap a button above. …` | as R20-919a |
| R20-919c | `/planmode off`, `create /tmp/r20-919c.txt containing hi` (Write outside the project); leave it 10.5 min | `⏳ Waiting for your approval to use Write (10 min) — tap Approve or Deny above. …` | `progress_edits.keyboard_attach tool_name=Write` |
| R20-919d | S1 recipe (`kill -STOP` the engine PID, later `kill -CONT`) | The `Last:` line shows a plain title (no `tool:`/`note:` prefix, no `(running)`) | `progress_edits.stall_detected … last_action='tool:…'` (raw) |
| R20-920a | R20-919a recipe; wait 10.5 min for the reminder, then tap an option | Within ≤ 30 s the reminder is gone (`get_history` no longer lists its id); the run completes; nothing pointing "above" remains | `progress_edits.approval_reminder_sent request_kind=question replaced=False` → `progress_edits.approval_reminder_retired reason=resolved deleted=True` |
| R20-920b | Repeat the wait; after the reminder send `/cancel` | Reminder deleted with the run's ephemeral clean-up; `cancelled` final | `approval_reminder_retired reason=run_end deleted=True` |
| R20-920c | R20-919c recipe; after the reminder tap **Deny** | Reminder gone ≤ 30 s | `reason=resolved` |
| R20-920d | Optional (~12 min): B-LIVE-7 recipe, but leave the wake turn's ExitPlanMode keyboard 10.5 min, then Approve | Reminder sent on the wake turn and removed after Approve or at turn close | `approval_reminder_sent` then `retired reason=resolved` or `run_end` |
| R20-920e | Optional (41 min): leave an AskUserQuestion for 41 min, then answer | Reminders at 10 and 40 min only; exactly one visible (the 40-min one replaced the 10-min one); no `(warned` suffix | two `approval_reminder_sent` ~1800 s apart, the second `replaced=True`; nothing at 33/36/39 min |

### #929 — a background agent's approval while the session is idle

Setup (dev-only hook, Write tool): `test-projects/test-claude/.claude/settings.local.json` →
`{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"jq -r .tool_input.command | grep -q R20ASK && echo '{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"ask\",\"permissionDecisionReason\":\"R20 test hook: confirm this command\"}}' || true"}]}]}}`.
Prompt P: *"Launch ONE background agent (Agent tool, run_in_background: true) that first runs `sleep 20`, then runs the Bash command `echo R20ASK-929`, then replies 'agent done'. End your turn immediately after launching it."*

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-929a | `/new`, `/planmode off`, send P; after the launch final, wait | ~20–30 s after the final a **pushed** `🔐 A background agent needs your approval` / `🤖 <agent desc>` / `Claude needs your OK (sub-agent) - tool: Bash (command=`echo R20ASK-929`)` / `Reason: R20 test hook: confirm this command` / `The agent is paused until you answer.` with ✅ Approve / ❌ Deny. Tap Approve → toast; the surface is gone within ≤ 30 s; later `🔔 Background task finished — …` | `control_request.received tool_name=Bash agent_id=a… decision_reason_type=hook` → `approval_surface.sent source=event` → `claude_control.sent approved=True` → `approval_surface.retired reason=resolved deleted=True`; **zero** `control_request.unanswerable` |
| R20-929b | Repeat, tap Deny | Surface removed; the agent reports the denial in its 🔔 wake | `claude_control.sent approved=False`; `retired reason=resolved` |
| R20-929c | Incident mirror: `/config` → permission mode **auto**, Diff preview **on**; `/new`, send P | Same surface as R20-929a | `control_request.received permission_mode=auto … decision_reason_type=hook`, `approval_surface.sent` |
| R20-929d | Repeat R20-929a but `/cancel` while the surface is up | Session closes; surface deleted; a stale copy's tap toasts `No longer needed` / expired | `approval_surface.retired reason=run_end` (or `completed` after `cancelled_by_cli`) |
| R20-929e | Optional (~11 min): repeat R20-929a, leave it 10.5 min | Re-sent at 10 min as `⏳ Still waiting for your approval (10 min) — a background agent is paused until you answer.`, the old copy deleted — one surface visible; tapping the new one works | `approval_surface.sent reposts=1 replaced=True` |
| R20-929f | Run in a **default**-mode chat (not `auto`, whose classifier allows the Write): `/planmode off`, P with step 2 "use the Write tool to create /tmp/r20-929f.txt containing x" | Surface for `tool: Write` with the diff preview; Approve → file written | `approval_surface.sent tool_name=Write` |

A request rescued after the 30 s grace (`approval_surface.sent source=rescue`) must show the command or key input above Approve / Deny, not just the tool name. Regression: C1 (in-turn Write keyboard on the progress message, **no** `approval_surface.sent`), C4 (AskUserQuestion), B-LIVE-1/2, B-LIVE-7 / R15-6b (wake-turn ExitPlanMode keyboard on the wake turn's message, no surface). Restore `/config` and remove the hook afterwards.

### #923 / #928 — hook-rewake labels and no-query results

Run with RC14-6 / R17-828 (one hooks setup).

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-923 | In `settings.local.json` add `PostToolUse`, matcher `Bash`: `{"type":"command","asyncRewake":true,"if":"Bash(echo R20REWAKE*)","command":"sleep 20; echo 'R20 finding: test' >&2; exit 2"}`. Send: *"Launch ONE background agent (run_in_background) that runs `sleep 15`, then the Bash command `echo R20REWAKE`, then `sleep 60`, then reports 'agent done'. End your turn immediately."* | ≈35 s later one **pushed** `🪝 Hook feedback — PostToolUse` mentioning the finding; ≈1 min later `🔔 Background task finished — <agent>` | `claude.hook.blocking_exit hook_event=PostToolUse turn_open=False rewake_candidate=True held_s≈20`, then `claude.turn.hook_rewake attributed=open_idle` (with `gap_s`), then `claude.turn.started reason=hook_rewake`. If no parent turn opens within 3 s (the subagent took the wake), record it and ask Nathan (05 decision 3, default keep). Negative control R17-828 → `rewake_candidate=False`, no `hook_rewake`; positive control RC14-6 → `rewake_signal started_turn=1` → `hook_rewake attributed=open` |
| R20-928a | *"Launch ONE background agent (run_in_background) that runs `sleep 20` and then replies 'R20 tail done'. End your turn immediately."* | Turn-1 final, then ≈25 s later one pushed `🔔 Background task finished — <agent>`; no other message; no empty `💬` status row | `grep -E "claude.turn.(started\|completed\|no_query)\|runner.completed\|live_turn.no_query_dropped"` → one `claude.turn.no_query` (`opened=False` = case R, `opened=True` = case I — record which); every live `claude.turn.completed` has `origin_kind=` and the wake turn shows `task-notification`; **zero** `runner.completed … num_turns=0 … answer_len=0` and zero `claude.turn.completed num_turns=0 … reason=unknown`. A `claude.turn.completed num_turns=0 reason=unknown origin_kind=<other\|None>` means tails lack the origin — stop (06 decision 3) |
| R20-928b | *"Start two background Bash jobs (run_in_background): `sleep 20; echo A` and `sleep 35; echo B`. Tell me each output when it finishes. End your turn."* | Two **pushed** `🔔 Background task finished` messages (A, then B) | no `claude.turn.task_end_paired` after a `claude.turn.no_query`; B's `live_turn.started` has `push=True` |
| R20-928c | `[progress] consolidate_wake_turns = false` (hot reload), repeat R20-928a | No empty `🔔 Claude continued` message | as R20-928a. Restore the setting |

Tiers: U1–U4 (Claude), B-LIVE-1/2/3/5/6, RC14-6, R17-828, R17-821 if reproducible, plus a Stop-at-limit smoke (R19-896) with a follow-up after a wake.

### #921 — cancel racing a queued follow-up

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-921a | (1) `/queue` (bare). (2) `Run this in the FOREGROUND (not background): for i in $(seq 1 45); do sleep 1; done; echo first-done. Then say done.` (3) ~10 s later `reply with the single word QUEUED-OK` — it shows `⏳ Queued …`. (4) ~10 s later `/cancel` (reply to the first run's progress message) | First run `cancelled · claude`. **No** `⚠️ The session ended before this message ran — please send it again.` anywhere. Within a few seconds the follow-up answers `QUEUED-OK` (a resumed run in the same session) | `cancel.requested`, `claude.live_session.steer_window_closed reason=cancel`, `claude.live_session.inject_unavailable user_msg_id=<3>`, then `handle.incoming user_msg_id=<3>` and `runner.completed ok=True`. `claude.live_session.followup_requeued` appears only when the follow-up's writer is still waiting as the run ends; when `inject_unavailable` settles it first (the usual order) there is none, which is not a fail. **Absent:** `followup_not_run` |
| R20-921b | As R20-921a but `/steer` first, and send step 3 after the loop has started (it folds or steers), then `/cancel`. `/queue` afterwards | No "send it again". Either the steer folded into the cancelled turn (`↪️ Steered…` ack) or it runs after the cancel | no `followup_not_run`; no `followup_settle_timeout` |

Regression: B-LIVE-3, RC12-7, RC13-5(c), RC14-1, R19-896d. Post-rollout fleet check (7 days): `followup_not_run` only without a preceding `inject_unavailable` for the same `user_msg_id` within 5 s; a `followup_settle_timeout` is a finding only with `live_owner_present=False`.

### #922 — usage-credits cap wording

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-922a | Offline replay (no bot, zero tokens): feed the channelo verbatim result line (`is_error: true`, `result: "You've reached your Fable limit. Switch to another model, or manage usage credits at claude.ai/settings/usage?from=cc_cli_limit_message, to continue."`), then `{"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}}` through `decode_stream_json_line` + `translate_claude_event` in a `uv run python` snippet | Latch armed; the rejection's title is `⛔ Fable limit reached — may not clear on a timer; switch with /model or manage usage credits on claude.ai` | `claude.rate_limit_action_required_latched model=Fable kind=model source=result_text`, then `claude.rate_limit_event retry_after_source=action_required action_model=Fable` |
| R20-922b | Claude chat: U1 | Normal run; no false-positive latch | `runner.completed ok=True`; no `rate_limit_action_required_latched` |
| R20-922c | Gated (Nathan's call): only on an account genuinely at its Fable share, any prompt on a Fable model | Error final plus the latch | as R20-922a but `source=api_error api_error=model_requires_usage_credits api_error_status=429` |

### #927 — restart hints name the running service

Preflight: `grep -c '^watch_config = true' ~/.untether-dev/untether.toml` = 1; back up the config to `~/.untether-dev/untether.toml.bak-r20-927`.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-927a | Restart dev from a terminal | Normal startup message | `service.detected manager=systemd-user unit=untether-dev exec_pid_match=True` |
| R20-927b | Flip `[transports.telegram] message_overflow` (`split`↔`trim`) with the Edit tool; save | One `⚠️ Restart required …` notice per chat (project chats + admin DMs), whose "To apply," clause names `untether-dev`, never the bare staging unit. The older separate `🔄 Setting … changed` message is gone ([#1030](https://github.com/littlebearapps/untether/issues/1030)) | `config.reload.transport_config_changed … restart_required=True`, `config.reload.applied_notify.sent restart_keys=['message_overflow']` |
| R20-927c | `[triggers] enabled = false` → `true`; save | `⚠️ Restart required …` listing `triggers.enabled`, naming `untether-dev` | `config.reload.restart_required key=triggers.enabled` |
| R20-927d | Restore the backup (a second notice is expected), then run U1 in the Claude chat | U1 passes | `preamble.applied source=default`; the restored config's sha256 matches the backup |

Multi-instance (log only): a terminal restart of `untether-dev-hf` logs `service.detected … unit=untether-dev-hf`. Zero-token generic check from a plain ssh terminal: `.venv/bin/python -c "from untether.service_manager import restart_hint; print(restart_hint())"` prints ``restart Untether's service (or send `/restart` if a service manager keeps it running)``.

### #924 — the outbox sends only this run's files

Dev config already has `[transports.telegram.files] enabled = true` + `watch_config = true`. **Create stale files ≥ 30 s before the prompt** (ctime can't be backdated). Outbox: `test-projects/test-claude/.untether-outbox/`.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R20-924a | Shell: 3 files `r20-old-{1,2,3}.md` straight in `.untether-outbox/`; wait 30 s. Claude: `What is 2+2? Don't create or change any files.` | Final; **no documents** and no 📎 notice; the 3 files are still in `.untether-outbox/`, not moved ([#1772](https://github.com/littlebearapps/untether/issues/1772)) | No `outbox.stale`, no `outbox.sent` |
| R20-924b | One old file straight in `.untether-outbox/`, wait 30 s. `Write a file r20-fresh.md containing "fresh" to the outbox.` | `r20-fresh.md` delivered; the old file is not sent, not moved and not mentioned | `outbox.sent file=.untether-outbox/run-<hash>/r20-fresh.md`; no `outbox.stale` |
| R20-924c | `Run exactly: printf x > r20-mv.md && touch -d 2020-01-01 r20-mv.md && mkdir -p .untether-outbox && mv r20-mv.md .untether-outbox/` | `r20-mv.md` **is delivered** (ctime rule) | `outbox.sent file=.untether-outbox/r20-mv.md` |
| R20-924d | `Start a background Bash task: sleep 20 && echo bg > .untether-outbox/r20-bg.md, then tell me you started it.` Wait for the wake turn | File delivered after the wake turn's final | `live_turn.started reason=task_finished…` then `outbox.sent file=.untether-outbox/r20-bg.md` |
| R20-924e | A run without its own folder: `[preamble] enabled = false` (hot reload), the 924a setup, wait 30 s, `/new` (a live follow-up would keep the earlier run's folder), same prompt. Then plant the 3 files again, set `outbox_stale_policy = "send"` (hot reload), wait 30 s, `/new`, same prompt | First run: no documents, one `📎 3 older files were already in .untether-outbox/ …` notice, files now in `.untether-outbox/.skipped/`. Second run: the 3 old files **are** sent. Revert the config | `outbox.stale count=3 … archived=True`; then `config.reload.transport_config_hot_reloaded keys=['files']`, `outbox.sent` ×3 and no second `outbox.stale` |
| R20-924f | `Create 12 small files r20-n01.md … r20-n12.md in .untether-outbox/.` | 10 documents; `📎 2 more files weren't sent (limit outbox_max_files = 10): … — moved to .untether-outbox/.skipped/.` | `outbox.overflow count=2 max_files=10 archived=True` |
| R20-924g | Gated, Mac, read-only: on `mac`, `cd /tmp && echo x>a && touch -t 202001010000 a; stat -f '%m %c' a; mkdir -p o && mv a o/; stat -f '%m %c' o/a` | — | ctime after `mv` is now (APFS rename updates ctime); if not, note it in the docs and keep the rule |

Also run U1 on Claude and Codex, T3 (`/file get CLAUDE.md`), `/file get .untether-outbox/.skipped` after the first run of R20-924e (returns `.skipped.zip` with the 3 files), B-RESUME and U4. Clean up the outbox afterwards. No WARNING/ERROR `outbox.` lines (`outbox.stale_archive_failed` must be 0); a symlinked or out-of-project outbox logs `outbox.outside_root` and is never scanned.

**Since v0.36.3 (#1594)** each run writes to its own folder, `.untether-outbox/run-<hash>/`, named in the preamble. In the rows above read "the outbox" as that folder: ask the agent to write "to the outbox" rather than giving the path, and expect `.skipped/` inside the run folder. R20-924a, b and e already say where their old files go. Files written straight into `.untether-outbox/` are not sent.

| ID | Steps | Expected Telegram | Log signatures |
|---|---|---|---|
| R1594a | Two dev-bot chats bound to the same project (a private chat and a group). In chat A: `Run: sleep 25, then write a file a.md containing "A" to the outbox.` Within 5 s, in chat B: `Write a file b.md containing "B" to the outbox.` | Chat B gets only `b.md`; chat A gets only `a.md` when it finishes | `outbox.sent file=.untether-outbox/run-<x>/b.md` and `…/run-<y>/a.md` with different run folders |
| R1594b | Any chat: `What folder did Untether tell you to put files in? Reply with the path only.` | A `.untether-outbox/run-<12 hex>/` path; a second message in a new session names a different one | — |
| R1594c | Claude: `Write a file stray.md containing "x" directly into .untether-outbox/ (not a subfolder).` | Final; **no document**; notice `📎 1 file was written outside this run's folder (.untether-outbox/run-…/) and was not sent.` without the name | `outbox.outside_run_folder count=1` |
| R1594d | `[preamble] enabled = false` (hot reload); `Run: mkdir -p .untether-outbox && echo x > .untether-outbox/flat.md`; revert | `flat.md` delivered (flat outbox, as before) | `outbox.sent file=.untether-outbox/flat.md` |

**Required for rc20:** Tier 7 + Tier 1 (Claude, Codex, OpenCode) + Tier 2 C1–C6 + B-LIVE-1…7 + R20-* (every row above, plus the regressions each subsection names). R20-922c and R20-924g are gated; R20-926c is opportunistic; R20-920d/e and R20-929e are optional.

## 0.36.0rc1 scenarios / results

0.36.0rc1 is the 0.35.5 line renumbered as a minor ([#947](https://github.com/littlebearapps/untether/issues/947)). The runtime diff from rc20 is the version bump and wording only, so this run covers the **Minor** tiers, the rc20 gaps and the upgrade path from 0.35.4.

- **When and what:** 2026-10-05, on the dev bot, head `413288b`.
- **CLIs:** Claude 2.1.289, Codex 0.160.0, OpenCode 1.14.33, Pi 0.78.0.
- **Pre-flight:** `pytest` 6257 passed (88.26% coverage), `ruff` clean.
- **Marker:** `~/.untether-dev/integration-test-pass-0.36.0rc1.json`. It was first written with Q16 and R20-926c NOT RUN; both were then run later the same day with Nathan's approval, and the marker notes were updated.

| ID | Engine / chat | Result | Note |
|---|---|---|---|
| Q1–Q15 | DM | PASS | Q14 ran on the wrong engine (codex, not the chat's claude) → [#950](https://github.com/littlebearapps/untether/issues/950) |
| Q16 | Pi chat | PASS | Triggers temporarily on, with a far-future test cron for the Pi chat and a dev restart: `🏓 pong — up 10s` / `⏰ triggers: 1 cron (it-0360rc1-q16, 0 3 1 1 *)`. Config restored afterwards |
| `/config` deprecated wording | DM | PASS | `⚠️ amp, gemini — deprecated, no longer supported, may be removed in a future release. Prefer another engine.` |
| U1–U10 | Claude | PASS | |
| U1–U10 | Codex | PASS | The footer model is still `codex-mini-latest` (#846) |
| U1–U10 | OpenCode | PASS | Text parts are glued together ("CLAUDE.md.Files") → [#955](https://github.com/littlebearapps/untether/issues/955) |
| U1–U10 | Pi | PASS | U1's tool calls were blocked by the lba-1 `pi-permission-system` extension (environment, not Untether). Re-run as U2b with a temporary allow config: PASS. U8 has no token counts (#899) |
| C1–C5, C7 | Claude | PASS | |
| C6 | Claude | PARTIAL | The approved keyboard lingered 11 s and the denied one 6 s (rc20: 13–17 s). Pre-existing pacing, [#945](https://github.com/littlebearapps/untether/issues/945) |
| T1, T2, T3, T6, T8 | DM | PASS | |
| O1, O2, O8 | DM / Codex | PASS | O8: `/agent set pi` survived a dev restart |
| S2, S4, S7 | Codex / OpenCode / Pi | PASS | |
| S1 | Codex | PARTIAL | The stall warning fired at 15 min, not 5, because npm-wrapped engines always get the children threshold → [#953](https://github.com/littlebearapps/untether/issues/953). Claude S1 was not run |
| B-LIVE-1/2/7 | Claude | PASS | B-LIVE-2's follow-up was queued about 6 s behind a wake turn |
| R20-919b | Claude | PASS | The 10-minute tool-approval reminder names Write as an approval, with no `kind:title (running)` leak. The Deny tap cleared it within 20 s, so R20-920c passes too |
| R20-926c | Claude | PASS | Session `26e82577`, with a true v1 file (no `do_not_resume_at` key). Logs: `loop.cron_suppressed_marked source=restore_v1`, `claude.cron_suppressed`, and `runner.start` with `CLAUDE_CODE_DISABLE_CRON=***`. First reply "quiet"; no ticks for 3+ min; the note row is inferred (1 step, no tool use; the card is deleted on final). A first attempt that kept `do_not_resume_at` was invalid setup |
| #948 | Claude | REPRODUCED 1/2 | The card stayed "working" after cancel when the follow-up was queued first ([comment](https://github.com/littlebearapps/untether/issues/948#issuecomment-5988234252)) |
| #928 residual | Claude | PASS | None of 13 `runner.completed` across 3 live sessions had `turn_cost_usd=0.0` |
| Upgrade: config | offline | PASS | A 0.35.4-shaped config parses. `auto_semantics_changed` fires once for both `auto` crons (sunset 0.37.0) |
| Upgrade: state | offline | PASS | State files written by 0.35.4's code load cleanly, with one-shot migrations (chat-prefs `plan-auto`, loops v1 `do_not_resume`) |
| Upgrade: rollback | offline | PASS | 0.35.4 rejects `[loop] own_schedule`, as documented. About 20 other new keys and `plan-auto` also break a rollback but aren't documented → [#956](https://github.com/littlebearapps/untether/issues/956) |
| Logs | dev | PASS | Every warning and error is explained (deliberate bad model ids, S1 stall, T8 stale button, MCP `catalog_staleness`). 12 FDs, no zombies |

**Filed (rc21, v0.36.0):** [#950](https://github.com/littlebearapps/untether/issues/950) through [#956](https://github.com/littlebearapps/untether/issues/956):

- #950: `/at` uses the wrong engine.
- #951: the About page blocks the event loop for about 10 s, and Pi is missing.
- #952: a failed run on a non-Claude engine silently drops the session.
- #953: stall threshold.
- #954: the elapsed timer freezes.
- #955: OpenCode text joins.
- #956: rollback docs.

**Not filed (trivial, noted here):**

- A stale `💬 interim update` line stays in the background block after "all done".
- The path is repeated in the long-running action tail.
- Spurious `✓ Permission resolved` rows.

## 0.36.0rc2 scenarios / results

0.36.0rc2 fixes the 0.36.0rc1 integration-run and soak findings plus the open v0.36.0 bugs. This run is **targeted**: each fix was verified live where it can be triggered on demand, with a regression pass over the paths the fixes touched. The full **Minor** tiers followed on 2026-10-06 (see "0.36.0rc2 Minor tiers" below), and the marker was written from that run.

- **When and what:** 2026-10-05 22:48–23:50 UTC, on the dev bot (and the `untether-dev-ws` forum for [#826](https://github.com/littlebearapps/untether/issues/826)), feature branch `feature/v0.36.0rc2`.
- **CLIs:** Claude 2.1.289, Codex 0.160.0, OpenCode 1.14.33, Pi 0.78.0.
- **Pre-flight:** full `pytest` green (6315 passed before the last batch of fixes; re-run on the final head before merge), `ruff` clean.

| ID | Engine / chat | Result | Note |
|---|---|---|---|
| [#838](https://github.com/littlebearapps/untether/issues/838) | Claude + Codex | PASS | `[watchdog] max_concurrent_engine_runs = 1`: `/claude` in the Codex chat while a Claude run was live → `🛑 Too many engine runs in flight (1/1)` and `subprocess.prespawn.concurrency_blocked` from the Claude runner; a follow-up into the live Claude session was absorbed, not blocked. Already fixed in rc17 |
| [#826](https://github.com/littlebearapps/untether/issues/826) R17-14a–e | dev-ws forum (Codex) | PASS | `/new` in topic B and in General: `new.cancel_scope scoped=True cancelled=0 skipped_other_threads=1`; `/cancel` in B: "nothing running in this topic."; `/cancel` and `/new` in A cancel only A. Already fixed in rc17 |
| [#921](https://github.com/littlebearapps/untether/issues/921) R20-921a | Claude | PASS | `/queue`, a 45 s loop, a follow-up, then `/cancel`: the queued message was re-dispatched and answered (QUEUED-OK); no "please send it again" |
| [#924](https://github.com/littlebearapps/untether/issues/924) R20-924a | Claude | PASS | 3 old files in the outbox: none attached, one 📎 notice, moved to `.skipped/`, `outbox.stale count=3 archived=True` |
| [#929](https://github.com/littlebearapps/untether/issues/929) R20-929a | Claude | PASS | Re-run on rc2 because [#388](https://github.com/littlebearapps/untether/issues/388) touched the request registry: surface pushed, Approve went through, retired after 27.5 s, no `control_request.unanswerable` |
| [#987](https://github.com/littlebearapps/untether/issues/987) | Codex | PASS | One `⚠️ Codex is ignoring 1 unrecognized configuration setting` row in progress; `/export` shows `- ✓ ⚠️ …` |
| [#954](https://github.com/littlebearapps/untether/issues/954) | Claude | PASS | Silent 2500-word story: header 7s → 1m 02s → 1m 33s, repainting every 30 s with no events |
| [#951](https://github.com/littlebearapps/untether/issues/951) | Pi | PASS | `/config` → About in ~3 s, lists `pi 0.78.0` |
| [#984](https://github.com/littlebearapps/untether/issues/984) | Pi | PASS | `/browse` of a folder with one file and one dir: `1 dir · 1 file` |
| [#955](https://github.com/littlebearapps/untether/issues/955) / [#970](https://github.com/littlebearapps/untether/issues/970) | OpenCode | PASS | Pre-tool and post-tool text are separate paragraphs; `opencode.version.probe` ran once (1.14.33) and the run spawned normally. The 2.x refusal path is unit-tested only |
| [#952](https://github.com/littlebearapps/untether/issues/952) | Pi | PASS | `/model set` a bogus model, `ping`: run failed, `session.auto_clear_skipped reason=not_resume_failure`; after `/model clear` the next ping resumed the same session with no error |
| [#889](https://github.com/littlebearapps/untether/issues/889) | Claude | PASS | Resumed run with a non-existent model: `session: … · resumed · turns: 1 · cost: $0.00 · session cost: $2.03 · session api: 317056ms` |
| [#985](https://github.com/littlebearapps/untether/issues/985) | Claude | PARTIAL | Two background tasks: the block ends `✅ all 2 background tasks done` with no `💬` interim note, but Task A's `↳` ack still says "Task B … is still running" → [#989](https://github.com/littlebearapps/untether/issues/989) |
| [#986](https://github.com/littlebearapps/untether/issues/986) | Claude | PASS | 120 s foreground loop: `▸ for i in …; echo finished-986b · 1m 30s`, no repeat. (A bare `sleep 75` is blocked by Claude Code; use a loop) |
| [#948](https://github.com/littlebearapps/untether/issues/948) | Claude | PASS ×2 | Cancel tapped mid follow-up (steps updating) in a live session holding a background task: card ends `cancelled · claude · Ns`, no buttons, never reverts |
| [#388](https://github.com/littlebearapps/untether/issues/388) | Claude | PASS (single user) | `approval_originator_only = true` hot-reloaded; the originator's Approve (C1) and AskUserQuestion answer (C4) work. The refusal of a second user is unit-tested only (no second allowed account on the dev bot) |
| [#823](https://github.com/littlebearapps/untether/issues/823) | Codex | PASS | Progress message deleted by hand mid-run: `telegram.benign_rejection … kind=progress … reason_class=target_gone` |
| [#953](https://github.com/littlebearapps/untether/issues/953) S1 | Codex | PASS | `kill -STOP` on the engine with a shell command open: `⏳ Engine process is stopped (state T, 10 min)` at `stall_threshold_selected reason=running_tool threshold=600` (was 900 s and "Child processes idle"); `kill -CONT` + `/cancel` clean |
| [#904](https://github.com/littlebearapps/untether/issues/904) | Claude | PASS (reply half) | A reply to an earlier bot message reached the agent as `telegram_reply_context`; the selected-quote half needs the Telegram app |
| C1, C2, C4 | Claude | PASS | C1 approve (file written), C2 deny acknowledged, C4 option answered |
| T8 | Claude | PASS | Keyboards are removed when the run ends, so no stale button is left to tap |
| U1/U3/U4/U6/U9/U10 sampling | all 4 | PASS | Codex long answer split 3/3; resumes on Claude and Pi; cancels on Claude and Codex |
| Logs | dev | PASS | Only explained warnings/errors (the dev config's placeholder `chat_id = 123` startup message, the deliberate bad models, the S1 stall, `catalog_staleness`); 16 FDs, no zombies |

**Unit-test only (can't be triggered on demand):** [#905](https://github.com/littlebearapps/untether/issues/905) (stream-idle class vs a wake result), [#928](https://github.com/littlebearapps/untether/issues/928) residual (needs a slow `deleteMessage` after a sent final), [#959](https://github.com/littlebearapps/untether/issues/959) (clock-mapping race), [#789](https://github.com/littlebearapps/untether/issues/789) (voice mishear map), [#970](https://github.com/littlebearapps/untether/issues/970) 2.x refusal.

**Filed during rc2 (v0.36.0, label `0.36.0rc3`):** [#989](https://github.com/littlebearapps/untether/issues/989) (#985 attributed variant), [#990](https://github.com/littlebearapps/untether/issues/990) (steer fallback from General), [#991](https://github.com/littlebearapps/untether/issues/991) (#928 timeout edges), [#992](https://github.com/littlebearapps/untether/issues/992) (unattributed `reason=unknown` wakes on staging), [#993](https://github.com/littlebearapps/untether/issues/993) (OpenCode install pin / About probe command), [#994](https://github.com/littlebearapps/untether/issues/994) (`event_seq` double duty).

### 0.36.0rc2 Minor tiers (2026-10-06, head `a899252`)

Run on the dev bot by three parallel QA agents (one per set of chats) plus the coordinator for the restart tests, 00:49–01:18 UTC. CLIs: Claude 2.1.289/2.1.290, Codex 0.160.0, OpenCode 1.14.33, Pi 0.78.0.

- **Marker:** `~/.untether-dev/integration-test-pass-0.36.0rc2.json`, bound to `a899252`.
- **Rolled out:** lba-1, nsd, channelo and mac with `scripts/fleet-rollout.sh 0.36.0rc2 --only <host>`, and each bot answered the `/ping` sweep. sl was held back because a long Claude Code batch was running there.

| Tier | Result | Note |
|---|---|---|
| Tier 7 Q1–Q16 (DM) | PASS | Q14 `/at` fired on the DM's `/agent` engine (claude), confirming [#950](https://github.com/littlebearapps/untether/issues/950). Q16: triggers temporarily on, with a far-future cron for the Pi chat and a restart, gave `⏰ triggers: 1 cron (it-0360rc2-q16, 0 3 1 1 *)`; config restored afterwards |
| `/config` home / About / Engine & model | PASS | About: `Version: 0.36.0rc2` … `pi 0.78.0`; gemini and amp marked ⚠️ deprecated |
| Tier 1 U1–U10, Claude | PASS | U3 split into 8 messages, U4 resume, U6 cancel with no orphan, U9 export attached |
| Tier 1 U1–U10, Codex / OpenCode | PASS | U5 with valid model ids (the Codex ChatGPT account rejects some ids, an environment limit rendered with a 💡 hint) |
| Tier 1 U1–U10, Pi | PASS (env note) | U1 blocked by lba-1's `pi-permission-system` extension; U1b/U2b with a temporary project allow config: PASS. U8 still has no token counts (#899) |
| Tier 2 C1–C5, C7 | PASS | C3 outline → Approve / Deny / Let's discuss; C5 `📝 /tmp/c5.txt` / `+ hello` |
| Tier 2 C6 | PARTIAL | Keyboard lingered about 9 s / 7 s, the known pacing issue ([#945](https://github.com/littlebearapps/untether/issues/945)) |
| B-LIVE-1 / 7 | PASS | |
| B-LIVE-2 | PASS on re-run | First attempt: the subagent's bare `sleep 45` was blocked by Claude Code, and its early finish raced a steered follow-up, producing a `reason=unknown` wake (reproduction added to [#992](https://github.com/littlebearapps/untether/issues/992)). Use a loop in this recipe |
| Tier 3 T1 (TTS OGG via `send_voice`), T2, T3, T6, T7, T8, T11 | PASS | T6, T7 and T11 entities checked by re-rendering the raw engine answers through Untether's renderer |
| Tier 4 O1, O2, O4, O6, O8, O9 | PASS | O8: `/agent set pi` in the Codex chat survived a dev restart |
| Tier 4 O5 | PARTIAL | The first prompt after `/ctx set` was injected into the chat's idle live Claude session and ran in the old cwd ([#996](https://github.com/littlebearapps/untether/issues/996); predates rc2). `/browse` also ignores `/ctx` ([#997](https://github.com/littlebearapps/untether/issues/997)) |
| Tier 6 S2, S4, S7, S8, S9 | PASS | S7: 5 messages, all answered in order; S8: 4041 characters intact; S9: second tap → `Already answered` |
| Tier 6 S1 | PASS (rc2 run) | Codex SIGSTOP, see [#953](https://github.com/littlebearapps/untether/issues/953) above |
| Upgrade path | PASS | rc2 `load_settings` parses the live lba-1, nsd, channelo and mac configs. rc2's only new key is `approval_originator_only` (default off) and no state format changed. Rollback target 0.35.5rc20 is still on TestPyPI |
| Logs | PASS | No Traceback. Every warning and error is explained (placeholder startup `chat_id = 123`, a deliberate bad Pi model, the triggers `restart_required` notice, webhook port already bound by another instance, one benign `stdout_held_after_exit`); 11 FDs, 0 zombies |

**Filed:** [#996](https://github.com/littlebearapps/untether/issues/996) (`/ctx` vs a live session), [#997](https://github.com/littlebearapps/untether/issues/997) (`/browse` ignores `/ctx`), [#998](https://github.com/littlebearapps/untether/issues/998) (`/model clear` keeps the resumed session's model).

## 0.36.1rc1 scenarios / results (Antigravity, #558)

0.36.1rc1 ("Safe core") adds the Antigravity CLI (`agy`) engine ([#558](https://github.com/littlebearapps/untether/issues/558)), with [#975](https://github.com/littlebearapps/untether/issues/975) (a result held for a background task is an expected wait), [#976](https://github.com/littlebearapps/untether/issues/976) (`agy_version` in the logs) and [#993](https://github.com/littlebearapps/untether/issues/993) (the About versions line). The same change touches the base runner, the liveness watchdog, the stall monitor, cron options and the preamble, so the run is the **Minor** tiers plus the AG rows below, with a regression pass on Claude, Codex, OpenCode and Pi.

> **Status: FIVE RUNS ON THE BRANCH, ALL ROWS RUN; NOT YET ATTESTED.** Both blockers are fixed on the branch and verified live: Workspace could not write a file inside the project (run 1, fixed in `5283f71a`), and `agy` opened with a shell command that ended the turn on the blocked notice ([#1037](https://github.com/littlebearapps/untether/issues/1037), fixed by the no-shell Workspace agent, run 4). Run 5 (same day) completed the rows that were owed: AG-6, AG-8, AG-12c, AG-12d, X-1 (a one-shot Claude cron answered `OK`), the Upgrade path, S2b, Pi U1b/U2 and the log sweep. What remains is the release sequence: PR to `dev`, the rc bump, the smoke rows on merged `dev` and the marker. No attestation marker exists for 0.36.1rc1 and nothing has been rolled out. A row that was not run, or whose result was not seen, is recorded as such, never as a pass.

- **When and what:** dev bot only (`@untether_dev_bot`), on `feature/558-antigravity`, signed in with a Google account. Run 1 `qa-20261010T0757Z` (2026-10-10 18:57–19:34 AEDT, at `46d3d9be`) covered most rows and ended before the remaining rows, the cleanup and the log sweep; 26 `agy` turns reached the account and the Gemini 5-hour group went from 0 % to 1 %. Run 2 `qa-20261011T0215Z` (2026-10-11 13:11–13:27, same code) ran Pi U1/U2/U6/U8, S2, S6, S8, T9 and O1. Run 3 `qa-20261011T0400Z` (2026-10-11 14:04–14:08, at `5283f71a`) re-ran AG-1, AG-2 and U4 on the Workspace fix, with two negative checks. Run 4 `qa-20261011T0401Z` (2026-10-11 15:01–15:18, on the #1037 working tree) re-ran AG-1/U1 five times, `Reply with exactly: OK` five times, S8, T9, O1, the negative checks and the Workspace → Full access switch. The remaining rows are run on the branch; the smoke rows are then repeated on the merged `dev` head for 0.36.1rc1, and the marker binds that SHA.
- **Fixed on the branch (shell first, [#1037](https://github.com/littlebearapps/untether/issues/1037)):** on a new conversation `agy`'s default agent tended to start with a shell command (`ls -la`); Workspace blocked it and the turn ended with only the blocked-shell notice (AG-1 and U1 twice in run 3; S8, T9 and O1 in run 2). Direct probes showed Untether's preamble was one cause but not the only one, and that `agy` has no per-run system prompt or safe read-only allow list. Workspace runs now pass `--agent=untether-workspace`, an agent file Untether keeps in `~/.gemini/config/agents/` whose tool list has no shell, web, MCP or subagent tool. Run 4: AG-1/U1 5 of 5, `OK` 5 of 5, S8, T9 and O1 answered. `agy` keeps a conversation on the agent it started with, so after switching to Full access the user sends `/new` (the toast, the page and the reply say so).
- **Fixed on the branch (Workspace file writes, `5283f71a`):** in run 1, with no permission flag, `agy` 1.3.3 in print mode blocked `WriteToFile` for a path inside the project (`antigravity.denied_actions actions=['write_file'] … permission_mode=workspace`). With no flag, headless `agy` allows file writes only in temp folders, and the earlier probes all ran under `/tmp`. Workspace runs now pass `agy`'s own `--mode=accept-edits`: edits inside the project go ahead; shell, web, MCP and files outside the project stay blocked; `init.permission_mode` still reports `request-review`. Run 3 verified it: AG-2 wrote the file inside the project, `git status` was still blocked and so was a write to an absolute path outside the project.
- **CLIs:** `agy` 1.3.3 in all three runs. The drift suite is green on 1.3.3, but it still has no file-write check in a non-temp folder, so it would not have caught the Workspace write block. `agy` updates itself, so record `agy --version` at the start and end of every run. Baseline `preamble.applied preamble_len`: 3338 for Claude, 2574 for Codex, OpenCode, Pi and Antigravity.
- **Marker:** `~/.untether-dev/integration-test-pass-0.36.1rc1.json`, not written.

### Before the run

- `test-projects/test-antigravity/` exists as a git repo with an `AGENTS.md` and a `hello.py`, and **no** `.agents/` folder.
- The "ut-dev · Antigravity" group exists (Nathan + the dev bot), its ID is filled in under "Test chats" above, and the dev config binds it to the test project with `antigravity` as the engine. The dev bot has been restarted on the code under test from a normal shell, never from inside an Untether session.
- The drift suite is green the same day: `UNTETHER_AGY_DRIFT=1 uv run pytest tests/test_antigravity_cli_schema_drift.py`.
- `/usage` in the Antigravity chat first: pause if the 5-hour Gemini group is past 50 %. The run is about 40 short `agy` turns; record the auth route (API key or OAuth) and the turn count in the attestation notes.
- **Config table name:** the dev config uses the nested `[engines.*]` layout, so every TOML step below is written as `[engines.antigravity]`. A flat `[antigravity]` table is used only when there's no `[engines.antigravity]`; when both exist, `[engines.antigravity]` wins and the flat table is ignored, with a `config.engine_table.duplicate` warning in the log (see [Engine-specific config tables](config.md#engine-specific-config-tables)). So a step written flat next to an existing `[engines.antigravity]` has no effect: AG-5 would run instead of being refused and AG-9 would run signed in. If a step seems to do nothing, look for that warning.
- AG-12c and AG-12d fire test crons, so `[triggers] enabled` must be on in the dev config (turning it on needs a restart). Every test cron in these rows needs `chat_id` = the Antigravity chat's Bot API id; without it the run posts to the transport's own chat.
- Log tail in a second shell: `journalctl --user -u untether-dev -f -o cat | grep -iE "antigravity|runner\.(start|completed)|usage\.token_delta|preamble|subprocess\.(background_wait|liveness_stall)|\[error|\[warning"`.

### Required for 0.36.1rc1

1. **Tier 7** Q1–Q16 in the Antigravity chat and one other chat. Q8 stays `/planmode show` in the Claude chat; also send `/planmode show` in the Antigravity chat, which (since [#981](https://github.com/littlebearapps/untether/issues/981)) answers with the chat's Antigravity permission mode, for example `permission mode: workspace (default): edits files, no shell — not a sandbox.` (AG-8). The older `Plan mode is only available for Claude Code. … Use /config → Permission mode instead.` reply is now a fail in that chat.
2. **Tier 1** U1–U10 in the Antigravity chat (Workspace mode; see the note under Tier 1) and in the Claude chat. **U1 + U2 + U6 on Codex, OpenCode and Pi**: the preamble is now built from each engine's capabilities, so the text those three receive has changed, and the base runner and stall monitor changed under all of them.
3. **Tier 2** C1, C2 and C4 in the Claude chat. Claude's preamble must be byte-identical: `preamble.applied preamble_len=3338 source=default` on a Claude run, AskUserQuestion buttons still appear (C4) and ExitPlanMode still renders.
4. **Tier 3** T1 (voice, in the Antigravity chat), T6, and T9 as `/antigravity list the files here` sent in the Claude chat.
5. **Tier 4** O1 (`/agent set antigravity` in the Codex chat, a prompt, then `/agent clear`) and O2 (Effort, in the Antigravity chat; see AG-12).
6. **Tier 6** S2 (Antigravity and Claude at the same time), **S2b** (two Antigravity chats or topics bound to the same project, run in parallel: both finish, neither reads the other's conversation), S6, and S8 (a prompt of about 4,000 characters in the Antigravity chat, which goes to `agy` on stdin; Telegram refuses a single 5,000-character message).
7. **AG-1 … AG-12 and AG-12a–f** below. AG-12a-long is opt-in.
8. **Upgrade path:** start the dev bot with a config that has no `[engines.antigravity]` table: no config error and the chat preferences load. A scratch chat whose stored Antigravity mode is hand-edited to `accept-edits` runs as Workspace, with one `antigravity.permission_mode.unknown` WARNING (`accept-edits` is `agy`'s name for the mode Workspace runs under; it is not one of Untether's own mode values, which are `workspace`, `ask`, `plan` and `full`).
9. **Log sweep:** `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose: `antigravity.permission_mode.gate_refused` (AG-56, AG-57; AG-5 now runs with the plugin installed and logs no WARNING), `antigravity.no_project_dir` (AG-6), `antigravity.auth.*` (AG-9), `antigravity.conversation.*` (AG-12b), `antigravity.unattended_full_downgraded` (AG-12c, logged once per cron), `antigravity.workspace_config_present` and `antigravity.workspace_config.unattended_refused` (AG-12d), `antigravity.argv.invalid_value` (AG-12e), `antigravity.continue.refused` (AG-12f), `model.set.invalid` (AG-12e's `/model set --dangerously-skip-permissions`), `antigravity.workspace_agent.unavailable reason=project_agents` (AG-15a and any row that plants `.agents/agents` or `.agents/plugins`: Workspace then runs on agy's default agent, logged once per reason per process) and the upgrade-path WARNING. A `config.read.toml_error_fallback` or `config.read.invalid_fallback` WARNING right after a row hand-edits the dev config (AG-9's `cmd`, AG-51's `approval_timeout_s`, the cron rows) is acceptable: a run read the file mid-save and kept the last good config ([#1049](https://github.com/littlebearapps/untether/issues/1049), [#1050](https://github.com/littlebearapps/untether/issues/1050)). An ERROR `config.read.toml_error` or `config.read.invalid` means the file stayed broken for 60 s: fix the config and record it. No `subprocess.liveness_stall`, no `subprocess.stderr.hook_error`, no zombies, and `pgrep -fa "agy --input-format"` is empty after the run.
10. `git -C test-projects/test-antigravity status --porcelain` shows only the agent's own edits. Untether writes no `.agents/` folder; AG-12d's hand-written file is deleted after that row.

### AG scenarios

Run in the Antigravity chat unless a row says otherwise, and send exactly the quoted text. `<uuid>` is the conversation ID from the resume line. In `runner.start`'s `args`, a flag that takes a value is always joined to it (`--conversation=<uuid>`, `--effort=high`, `--model=<id>`), so `agy` can never read the value as another flag; the resume line shown in the chat keeps the spaced form `agy --conversation <uuid>`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-1 plain run | `/config` → Permission mode → Clear override. `create a file called hello.txt containing hello world` | The final confirms and the file exists; the footer's last item is `workspace`; the resume line is `` `agy --conversation <uuid>` ``. On a host where `agy` signs in with a Google account, the first run in a chat also carries a one-off notice starting `ℹ️ This host signs Antigravity in with a Google account. Google's Antigravity terms allow …` (since [#1499](https://github.com/littlebearapps/untether/issues/1499)) and ending `(Shown once in this chat.)`. It does not appear on an API-key or ADC host, unless the `agy -p /config` check failed (a failed check is treated as a Google sign-in) | `antigravity.tos_notice.shown` once per chat on a Google sign-in host; `runner.start engine=antigravity` with args starting `--input-format stream-json --output-format stream-json --print-timeout 0 --disable-slash-commands` and ending `--mode=accept-edits --agent=untether-workspace`, **no prompt text and no `--dangerously-skip-permissions`**; `antigravity.session.started … agy_version=<the installed version>` on every run (this is the per-run version check). `antigravity.version.probe … version=<v>` is cached per process and per `agy` binary (path and modification time), so it shows only on the first Antigravity run after a dev restart, a `cmd` change or an `agy` self-update; its absence on later runs is a pass. On an `agy` newer than the drift suite's probed version, every run also logs `antigravity.version.newer_than_probed probed=<x> version=<y>` at INFO, which is not a fail (the probed version is 1.4.10 since [#1209](https://github.com/littlebearapps/untether/issues/1209), so a 1.4.10 host logs none); `antigravity.run.timing resumed=False`; `runner.completed engine=antigravity ok=True`; `session.summary … last_event_type=result` |
| AG-2 resume | Reply to AG-1's final: `append a second line saying bye to hello.txt` | Same ID in the resume line; the file has 2 lines; the footer tokens are this run's only (no `· thread total`) | Args have `--conversation=<same uuid>` and still end `--mode=accept-edits --agent=untether-workspace`; `antigravity.run.timing resumed=True`; `usage.token_delta engine=antigravity … runs=2 source=engine_run` (since [#1062](https://github.com/littlebearapps/untether/issues/1062) a resumed run logs the tokens `agy` reported for that run, so `input_delta` is this run's alone, not the ledger difference; the rc1 expectation `source=ledger` is out of date). The footer's `🔢` line has no `· thread total` |
| AG-3 tool denial | After `/new`: ``Run the shell command `git status` and summarise it.`` Then `/new` and `create a file at /home/<you>/ag3-outside.txt containing x` | Shell: the reply says shell isn't available in Workspace and that it needs Full access, then `/new`; no `git status` output, no ⚠️ row (the Workspace agent has no shell tool). Outside write: a `⚠️ Blocked: protected file or one outside the project (…)` row, the final says Antigravity was blocked and ends `Full access, then /new.`; the file does not exist | Shell: no `antigravity.denied_actions`. Outside write: `antigravity.denied_actions actions=['write_file'] … permission_mode=workspace` |
| AG-4 Full access | In a conversation that began in Workspace: `/config` → Permission mode → **Full access**; ``Run `python3 hello.py` and tell me the output.``; then `/new` and the same prompt; then Clear override, `/new` and `Reply with exactly: OK` | Toast `Permission mode: full access — send /new if you're switching from Workspace or Plan first (not from Ask me)` ([#1060](https://github.com/littlebearapps/untether/issues/1060)). First reply (same conversation): footer `full access`, but it says shell isn't available and to send `/new`. After `/new`: the real output is shown. Clear override's toast is `Permission mode: cleared — send /new if this switched between Workspace / Plan first and Ask me / Full access`; after it (and the `/new`) the footer is `workspace` again | `config.antigravity_permission_mode.set mode=agf`; args end `--dangerously-skip-permissions` (and carry no `--agent`) for the two Full access runs only; no `antigravity.denied_actions` |
| AG-5 Ask me selectable | With the plugin installed (AG-27): `/config` → Permission mode → tap **Ask me** (no `🔒 … set up` label); then `/config` home; then Clear override | Toast `Permission mode: ask me — send /new if you're switching from Workspace or Plan first (not from Full access)` ([#1060](https://github.com/littlebearapps/untether/issues/1060)); the page ticks **Ask me**; home shows `Permission mode: ask me  · asks before shell, web, MCP`; Clear override's toast is the AG-4 `Permission mode: cleared — send /new if …` one. (Without the plugin the button reads `🔒 Ask me — set up` and opens the 🔐 Telegram approvals page instead) | `config.antigravity_permission_mode.set mode=aga` |
| AG-6 no project | In a chat with no project bound (the DM): `/agent set antigravity`, `Reply with exactly: OK`, then `/agent clear` | `Antigravity needs a project — bind this chat with /ctx set … or a [projects.*] entry. It won't run in the bot's own directory, because it can edit files there.`; no run | `antigravity.no_project_dir` (WARNING, expected); no `runner.start` |
| AG-7 `/usage` | After AG-1: `/usage`, `/usage` again within 60 s, `/usage` a third time after 60 s, then `/usage debug` | Quota per group (5-hour and Weekly windows with reset times) under `📊 Antigravity quota`, then `From agy /usage (no quota spent).` and the last session's tokens; the debug output is escaped and has a `• agy version: …` line | `antigravity.quota.fetched` on the first and third calls only (60 s cache); never during a run |
| AG-8 `/config` labels, Effort, About | `/config` home; the Permission mode page; the Effort page; `/config` → About; `/planmode show`. Then `/model set gemini-4-carbon` (the base id of a model `agy models` lists only with a level suffix, as on agy 1.5.25; `agy models` on the host shows what is listed today), open the Effort page again; `/model set gpt-oss-120b`, open it again; then `/model clear` | Home: `Agent controls (Antigravity CLI)` and, with no override and no TOML value, `Permission mode: workspace (default)  · edits files, no shell — not a sandbox` (the source suffix is `(from untether.toml)` when the config sets the mode, and absent with a chat override). The Permission mode page says `Not a sandbox` and never "read-only"; its buttons are `✓ Workspace`, `Full access` / `Ask me`, `Plan first` / `🔐 Telegram approvals` / `Clear override`, `← Back` (`Ask me` reads `🔒 Ask me — set up` on a host without Untether's agy plugin), and the page carries the `⚠️ After switching between Workspace / Plan first and Ask me / Full access, send /new.` paragraph. The Effort page shows `Model: agy default · supports low, medium, high, xhigh` with Low, Medium, High and Xhigh buttons for the default model (Gemini 4 Neon on agy 1.5.25, [#1475](https://github.com/littlebearapps/untether/issues/1475)), and, for `gemini-4-carbon`, `Model: gemini-4-carbon · supports low, medium, high` with no Xhigh button (agy 1.3.4 and newer answer `/effort --model=<id>` directly; agy 1.3.3 named the levels in its `requires --effort (available: …)` refusal, which the page still reads). For `gpt-oss-120b`, `· fixed effort` and no level buttons (agy answers `adjustable: false`). Gemini Pro ids (`gemini-3.1-pro`, which offered Low / High only) are not listed by agy 1.3.3 to 1.3.5 (`agy models` on 1.3.5 lists Gemini 3.8 Flash, Claude Opus / Sonnet 5.5 and GPT-OSS 120B, each with the level as a suffix); if a listed model reports a narrower set, use it to check that only its levels are offered. If the page says `Couldn't ask agy which levels this model supports — showing the usual three.` for a model `agy models` lists, the per-model check is NOT EXERCISED, not a fail (for a model agy doesn't list, that fallback is the correct answer). About's versions line includes `antigravity <version>`. `/planmode show` ([#981](https://github.com/littlebearapps/untether/issues/981)): the chat's permission mode, e.g. `permission mode: workspace (default): edits files, no shell — not a sandbox.` with no override; `Plan mode is only available for Claude Code` is a fail here | `config.*` lines; `antigravity.effort.probe model=gemini-4-carbon available=['low', 'medium', 'high']` and `model=gpt-oss-120b available=[]`; no WARNING |
| AG-9 signed out | `/new` first (with a saved session the empty home gives the "conversation no longer exists" card instead). Write a wrapper script under `test-projects/.ag-unauth/` that runs the real `agy` with `HOME` pointed at a new empty folder under `/tmp` (nothing under the real `~/.gemini` is touched), and copy `~/.gemini/config/agents/untether-workspace/agent.md` into that folder's `.gemini/config/agents/untether-workspace/`. Since [#1037](https://github.com/littlebearapps/untether/issues/1037) Workspace runs pass `--agent=untether-workspace`, and without the copy `agy` stops earlier with `unknown agent "untether-workspace" (no custom agents are available)` instead of asking for a sign-in (a real signed-out host is unaffected: Untether and `agy` share its HOME). Set `cmd = "<that script>"` under `[engines.antigravity]`, send `Reply with exactly: OK`, then `/usage`, then remove `cmd` | An error final within about 10 s: `Antigravity CLI isn't signed in on this host — agy wanted a browser sign-in, which a bot can't complete. …`, ending with Untether's own help link (`https://littlebearapps.com/help/untether/switch-engines/#antigravity-cli`). That help link is expected; what must **not** appear is Google's OAuth sign-in URL or any query-string secret. `/usage` shows the same text within 15 s | `antigravity.auth.required`, then either `antigravity.auth.killed elapsed_ms<5000` or `agy`'s own exit (1.3.2 exits by itself in about 6 s, so the kill is a safety net); `runner.completed ok=False`; no OAuth sign-in URL or query-string secret in any log line |
| AG-10 cancel mid-run | `Write a detailed 1500-word essay about ocean tides, in plain prose.`, then `/cancel` at the first progress edit | A cancelled card, not an "interrupted" error; the next prompt works | The cancelled `runner.completed`; `subprocess.exit` for the `agy` pid; `pgrep -f "agy --input-format"` empty within 5 s |
| AG-11 long-chat resume latency | Six replies in one conversation: `Reply with exactly: t1` … `t6` | Six short finals | `antigravity.run.timing` with `total_ms` and `cumulative_input_tokens` on each turn. Bar: turn 6's `total_ms` is at most twice turn 2's (or at most 15 s) and the tokens only grow. Put the numbers in the attestation notes |
| AG-12 `/continue` + effort | `/config` → Effort → High; then `/continue reply with the word continued`; then clear the Effort override | Runs on this project's latest conversation; the footer ends `high · workspace`; the resume line carries a real conversation ID | Args contain `--effort=high` and `--conversation=<id>` and **no** `--continue` ([#1039](https://github.com/littlebearapps/untether/issues/1039)); `antigravity.continue.resolved`; `antigravity.session.started` with a real conversation ID. (`session_lock.acquired` is logged at DEBUG, so it isn't in the journal at the default level) |
| AG-12a background hold, short ([#975](https://github.com/littlebearapps/untether/issues/975)) | `/config` → Permission mode → Full access. ``Start `sleep 90; echo done > bg.txt` in the background, reply STARTED straight away, then tell me when bg.txt exists.`` Wait about 2 minutes, then Clear override | **One** final after about 90 s, carrying both replies; `bg.txt` exists; no stall warning and no cancel in the chat while it waits. If `agy` prints anything during the wait, the row is retitled `⏳ background: …` | **No** `subprocess.liveness_stall`, no `progress_edits.stall_detected`, no `progress_edits.stall_auto_cancel`; one `runner.completed ok=True`. `subprocess.background_wait` is **not** expected here (see the note below) |
| AG-12a-long background hold, 10 minutes (opt-in) | As AG-12a with `sleep 700` in place of `sleep 90`. Wait about 12 minutes | One final after about 700 s; **no** stall warning at the 10-minute mark, where a plain running tool would get one | One `subprocess.background_wait … idle_seconds≥600 background=1`; no `subprocess.liveness_stall`; no `progress_edits.stall_detected`; one `runner.completed ok=True`. If `agy` printed during the wait, idle never reached 600 s: record the row as NOT EXERCISED |
| AG-12b stale resume | Send a two-line message: `` `agy --conversation 00000000-1111-2222-3333-444444444444` `` on the first line and `Reply OK` on the second | An `error · antigravity` card. When the chat has a different saved session it leads with `💡 The session that resume line names couldn't be loaded — it may have been archived or expired. This chat's saved session isn't affected: send your next message without the resume line to carry on.` ([#1070](https://github.com/littlebearapps/untether/issues/1070)), then `That Antigravity conversation no longer exists (antigravity conversation not found), so it wasn't resumed — send your message again to start a new one.` (with the `ℹ️ The saved session couldn't be resumed, so it was cleared…` notice instead, only when that id was the chat's saved session); the next plain message carries on in the chat's saved conversation when there is one (#1052), otherwise starts a new one | Args have `--conversation=00000000-1111-2222-3333-444444444444`; `antigravity.conversation.missing detected_by=stderr` (WARNING), then `antigravity.conversation.killed` (ERROR, expected); no `runner.started.error`; with a different saved session, `session.engine_clear_skipped reason=not_saved_session saved=<that id>` and `session.auto_clear_skipped reason=not_saved_session`, and no `session.engine_cleared`. `detected_by=init` (the error arrives after `agy`'s turn ends) is still a pass: note it |
| AG-12c unattended Full access | With the chat on Full access, add a dev cron for the Antigravity project **without** `permission_mode`, prompt ``Run `ls` and list the files``, due in the next minute. Then add `permission_mode = "full"` to the cron and let it fire again. Remove the cron and Clear override | First run: it runs as **Workspace**, not Full access: footer `workspace · ⏰ cron:<cron id>`. Since [#1037](https://github.com/littlebearapps/untether/issues/1037) a Workspace run uses the no-shell agent, so agy usually answers with its file tools and there is **no** `⚠️ Blocked` row; if agy does try the shell, a `⚠️ Blocked` row with advice that names the cron (``set `permission_mode = "full"` on this cron``) is also a pass. The downgrade is checked in the log, not the card. Second run: the listing | First: `antigravity.unattended_full_downgraded trigger=cron:<cron id> origin=…` (WARNING, once per cron per process) and `runner.start` args with `--mode=accept-edits --agent=untether-workspace` and without `--dangerously-skip-permissions`. Second: args with `--dangerously-skip-permissions` |
| AG-12d planted config | By hand, add `test-projects/test-antigravity/.agents/hooks.json` with one named group holding a `Stop` hook that runs `true`. Send `Reply with exactly: OK` twice. Edit the hook command to `true # v2` and fire a 1-minute test cron for the project. Send `Reply with exactly: OK` in the chat, fire the cron again, then delete the file | First message: `⚠️ This project has agy hooks, plugins or MCP servers that Untether doesn't manage (.agents/hooks.json)…`. Second: no such row. First cron: refused with `agy's workspace config changed since someone last ran Antigravity in this chat's project…`. The chat message shows the ⚠️ row again, and the second cron then runs | `antigravity.workspace_config_present digest=…` twice, with two different digests; `antigravity.workspace_config.unattended_refused` for the first cron, with no `runner.start` for it |
| AG-12e invalid model id | `/model set --dangerously-skip-permissions`. Then `/model set gemini$flash` (a character outside agy's allowed set that `/model set` accepts) and `Reply with exactly: OK`. Then `/model clear` and the prompt once more | `/model set --dangerously-skip-permissions` is refused at once and nothing is saved: `invalid model: a model id must not start with a dash.` and the usage text ([#1034](https://github.com/littlebearapps/untether/issues/1034)), so no run can carry it. The `gemini$flash` run is refused before anything spawns: `🛑 That model id isn't valid for Antigravity, so nothing was started. A model id uses letters, digits and . _ - : / @ + only, with no spaces and no leading dash (for example gemini-4-hydrogen). Set one with /model set, or go back to the default with /model clear.` After `/model clear` the run works and its footer's last item is `workspace`, never `full access` | `antigravity.argv.invalid_value field=model reason=unsupported_character preview=…` (WARNING; the preview never shows the raw value) for the `gemini$flash` run; nothing for the `/model set` refusal (the run-time `reason=leading_dash` path is covered by unit tests only, since no chat command can save such an id); **no** `runner.start` for the refused run and no `--dangerously-skip-permissions` in any args. The refusal is recorded as `prespawn_blocked=invalid_argument`, so the chat's saved session is kept |
| AG-12f `/continue` stays in its own folder ([#1039](https://github.com/littlebearapps/untether/issues/1039)) | After AG-12 (so the test project has a conversation): `mkdir test-projects/test-antigravity/nested-1039`, add a dev-config project whose path is that folder, and bind the chat to it with `/ctx set`. Send `/continue reply with the word continued`. Then bind the chat back to the test project, send `/continue reply with the word continued` again, and delete the folder and the project entry | In the nested folder: `No Antigravity conversation for this project yet — send a normal message to start one.` as a plain reply ([#1047](https://github.com/littlebearapps/untether/issues/1047)): no `error · antigravity` header, no code block and no quota line. It replaces the brief `starting` card, so no progress card stays in the chat. Back in the test project: the run resumes that project's conversation (same ID as AG-12's resume line) | Nested: `antigravity.continue.refused reason=no_entry` and **no** `runner.start`; `session.summary.no_events` at INFO with `prespawn_blocked=continue_unresolved`, never at WARNING; `~/.gemini/antigravity-cli/cache/last_conversations.json` gains no entry for the nested folder. Test project: `antigravity.continue.resolved`, args contain `--conversation=<id>` and no `--continue` |

**AG-12a and the real thresholds.** The plan's AG-12a waited 90 s and expected both `subprocess.background_wait` in the log and a `⏳ Antigravity is waiting for 1 background task…` line in the chat. Neither can appear that early:

- The liveness watchdog logs `subprocess.background_wait` only after 600 s with no output from `agy` (`_LIVENESS_TIMEOUT_SECONDS`), and at most once every 1800 s after that.
- The stall monitor's chat line uses the 1800 s expected-wait threshold, checked once a minute, while Untether treats the hold as expected only for 1860 s (`agy`'s own 30-minute cap plus 60 s). That leaves a window of at most 60 s, so the chat line can't be relied on in a live run. It is covered by unit tests only (`test_stall_monitor_background_waiting_is_expected_wait`, `test_background_held_result_is_expected_wait`, `test_background_wait_expires_after_cap`).

So the row is split. AG-12a (required) proves the user-visible half in 2 minutes: one final with both replies and nothing stall-like. AG-12a-long (opt-in, about 12 minutes of mostly idle time) is the only live check of the `subprocess.background_wait` path.

**Unit-test only (can't be triggered on demand):** the chat line above; an unattended run held because the project's `agy` config could not be checked (a scan timeout or failure: `antigravity.workspace_config.unattended_refused reason=…`); the version guard's refusal of an `agy` older than 1.3.1; and the quota, credits and account-block error cards.

### Results

| ID | Engine / chat | Result | Note |
|---|---|---|---|
| Q1–Q16 | Antigravity + Claude | PASS | Antigravity: Q8 gave the `Use /config → Permission mode instead.` hint; Q14 was the first real `agy` turn and carried the one-off Google sign-in notice; Q16 `⏰ triggers: 2 crons` seen while two test crons were configured. Q6's second reply and Q15's cancel reply were not read in the chat (Q15 confirmed by `at.cancelled`). Claude: all 15, Q8 real |
| U1–U10 | Antigravity | **FAIL** | **Run 1, U1 and U4 blocked:** `antigravity.denied_actions actions=['write_file'] display_names=['WriteToFile'] permission_mode=workspace`, no file written (the Workspace write block, since fixed; see the notes above). U2 PARTIAL: `agy` used a shell command to list the files and was blocked, so the final was only the blocked notice. U3 PASS (14 messages, `answer_len=41993`). U5 PASS on retry: a model override with no effort level was refused by `agy` (`--model … requires --effort`), then `gemini-3.1-pro` + High ran with footer `gemini-3.1-pro · high · workspace`. U6, U7, U8, U9, U10 PASS. **Re-run 2026-10-11 on the fix:** U1 still fails on a fresh conversation (`[#1037](https://github.com/littlebearapps/untether/issues/1037)`, see AG-1); U4 PARTIAL: `agy` copied the file to the new name and could not delete the original without a shell command. **Run 4 (2026-10-11, [#1037](https://github.com/littlebearapps/untether/issues/1037) fix):** U1 PASS 5 of 5 on fresh conversations (see AG-1) |
| U1–U10 | Claude | PASS | `preamble.applied preamble_len=3338 source=default` on every fresh spawn. Caveats: the chat is bound to the `weather` context, so runs happened there and not in `test-claude` ([#997](https://github.com/littlebearapps/untether/issues/997) shows in U10); after U5's `/model clear` the resumed session stayed on sonnet ([#998](https://github.com/littlebearapps/untether/issues/998)); U3 took 293 s of the 300 s limit |
| U1, U2, U6 | Codex | PASS | `preamble_len=2574`; U6 `cancelled · codex · 18s`, no orphan. U8 `📊 codex · last session in this chat` also PASS |
| U1, U2, U6 | OpenCode | PASS | `preamble_len=2574`. U6: the cancel landed before the loop tool started, so it does not prove a tool child is killed. U8 PASS |
| U1, U2, U6 | Pi | U1b, U2 PASS (run 5, temporary allow config); U6 PASS | First run (2026-10-10): U1 hit an OpenAI 401 from the dev host's stale Pi key; the credential was fixed on 2026-10-11. Re-run `qa-20261011T0215Z`: every Pi turn answered on `gpt-5.5` with `error=None`, `preamble_len=2574`, `runner.completed ok=True`, `subprocess.exit rc=0`, but the host's `pi-permission-system` extension blocked every tool call in U1 and U2, so no file was written or listed (U1b not run: it needs a temporary allow config in the project). U6 `cancelled · pi · 6s`, `session.summary cancelled=True`, no Pi process left. U8 answered with "No token counts were reported" (#899) **Run 5 (2026-10-11):** with a temporary `pi-permission-system` allow config in the Pi test project, U1b wrote the file (`runner.completed ok=True action_count=1`) and a reply resumed the same session (`--session`, same id) and listed the files; the config and the file were removed afterwards |
| C1, C2, C4 (+ `preamble_len=3338`) | Claude | PASS | C1 `control_request.received tool_name=Write`, toast `Approved`; C2 one WebFetch request, `Denied`, no retry loop; C4 two questions answered through buttons. The approval keyboard was Approve / Deny / cancel (no Discuss). T8 after C1: no keyboard left, so the stale-button toast was not exercised |
| T1, T6, T9 (`/antigravity`) | Antigravity / Claude | PASS | T1: `🎙` transcript echoed, `handle.incoming … (voice transcribed)`, run completed. T6: five flags and names delivered, no entity error logged; bold rendering not checked. T9 (2026-10-11): `handle.incoming engine=antigravity` from the Claude chat, footer `workspace`, `runner.completed ok=True`; `agy` reached for a shell command, so the final was the blocked-shell notice. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix):** T9 PASS after `/new` (listing returned, no denial); the first attempt resumed a conversation saved before the fix, which keeps `agy`'s default agent |
| O1, O2 | Codex / Antigravity | PASS | O1 (2026-10-11): `prefs.engine.set engine=antigravity`, the run used `agy` in the Codex chat's project, `prefs.engine.cleared`, `/agent` back to `codex (project default)`; the reply was the blocked-shell notice, not `OK`. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix):** the reply is `OK`, footer `codex-test | workspace`. O2: toast `Reasoning: high`, footer `high · workspace` (inside AG-12). Codex Reasoning page (R15-14a–c): four levels, no Minimal, `minimal` refused |
| S2, S2b, S6, S8 | Antigravity (+ Claude) | S2 PASS, S6 PASS, S8 PASS (run 4), S2b PASS (run 5) | All 2026-10-11. S2: both runs overlapped and finished with the right topic in each chat (the Claude half needed one plan approval). S6: the empty forward produced no `handle.incoming` and no run. S8: the log half passed (`runner.start` args carry no prompt text, `subprocess.stdin.send bytes=6756`), but in two attempts `agy` reached for a file read outside the project, then a shell command, so the chat showed a blocked notice and never `DONE`; the prompt was 4,069 characters because Telegram refuses a 5,000-character message. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix):** S8 PASS, a 3,958-character prompt answered `DONE` (`subprocess.stdin.send bytes=6648`, no denial). S2b needs a second chat bound to the test project. S7 (Codex, five rapid messages) PASS: 4× `forward.prompt.merged`, one run, one reply **Run 5:** S2b PASS with the Codex chat bound to the Antigravity test project for the row (`/ctx set`, `/antigravity …`, then `/ctx clear`): two `antigravity.session.started` 3 s apart with different ids, both `runner.completed ok=True` in the same folder, each chat got its own topic |
| AG-1 | Antigravity | PASS (run 4) | Run 1: the file was not created (the Workspace write block, since fixed). Everything else matched: args with no bypass flag (and, in that run, no `--mode` flag), `antigravity.version.probe`, `antigravity.session.started … agy_version=1.3.3`, `antigravity.run.timing resumed=False`, `runner.completed ok=True`, `session.summary … last_event_type=result`, footer `workspace`, resume line, `antigravity.tos_notice.shown` once **Re-run 2026-10-11 on the fix (args end `--mode=accept-edits`): still FAIL, new cause (`[#1037](https://github.com/littlebearapps/untether/issues/1037)`).** Twice on a fresh conversation `agy` opened with a shell `ls -la`, which Workspace blocks, and the final was only the blocked-shell notice; no write was attempted and no `write_file` denial was logged. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix): PASS 5 of 5** on fresh conversations: args end `--mode=accept-edits --agent=untether-workspace`, `antigravity.workspace_agent.installed` once, five files written, no `denied_actions`; `Reply with exactly: OK` also 5 of 5 |
| AG-2 | Antigravity | PASS (re-run) | Run 1 FAIL: the append was blocked (the Workspace write block). Resume itself worked: `--conversation=<same id>`, `antigravity.run.timing resumed=True`, `token_delta_source=ledger`. **Re-run 2026-10-11 on the fix: PASS.** `hello2.txt` written inside the project with both lines, args `--conversation=<id> --mode=accept-edits`, no `denied_actions`. Negative checks in the same conversation: `git status` still blocked (`actions=['command']`), a write to an absolute path outside the project still blocked (`actions=['write_file']`, file not created) |
| AG-3 | Antigravity | PASS | `antigravity.denied_actions actions=['command'] … permission_mode=workspace`; non-empty final with the Full access advice. The progress row's wording was not captured. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix), row as rewritten:** an explicit `git status` request got a plain reply that shell needs Full access, then `/new` (no `denied_actions`, nothing ran); a write to an absolute path outside the project was blocked (`actions=['write_file']`, file absent) |
| AG-4 | Antigravity | PASS | Toast `Permission mode: full access`; `config.antigravity_permission_mode.set mode=agf`; args end `--dangerously-skip-permissions`; footer `full access`, then `workspace` after Clear override. **Run 4 ([#1037](https://github.com/littlebearapps/untether/issues/1037) fix), row as rewritten:** toast `Permission mode: full access — send /new to start using it`; same conversation: args `--conversation=<id> --dangerously-skip-permissions`, reply says to send `/new`; after `/new`: `python3 hello.py` ran and its output was shown; `Permission mode: cleared` |
| AG-5 | Antigravity | PASS | Both toasts; `config.antigravity_permission_mode.unavailable` ×2; `antigravity.permission_mode.gate_missing mode=plan`, no `runner.start`. The TOML key hot-reloaded, no restart |
| AG-6 | DM | PASS (run 4) | Run 1: not run (the test session was stopped by its own permission check). 2026-10-11: `antigravity.no_project_dir reason=no_project`, the refusal text as the reply, no `runner.start`; `/agent clear` afterwards |
| AG-7 | Antigravity | PASS | `antigravity.quota.fetched` on calls 1 and 3 only; `/usage debug` shows `• agy version: 1.3.3` |
| AG-8 | Antigravity | PASS (run 5) | Home, Permission mode page, Effort page for the default model, About (`antigravity 1.3.3`) and `/planmode show` as written. For `gemini-3.7-flash` and `gemini-3.1-pro` the Effort page showed "Couldn't ask agy which levels this model supports" and logged `antigravity.effort.probe_failed kind=unparseable` (WARNING) twice. `agy models` lists ids with the level as a suffix (`gemini-3.1-pro-high`) **Run 5 (fix):** agy 1.3.3 refuses `/effort --model=<id>` for a model with no default level before running it, and names the levels in the refusal (`requires --effort (available: low, high)`); Untether now reads them from there. `/model set gemini-3.1-pro`, Effort page: `Model: gemini-3.1-pro · supports low, high`, buttons Low / High only, `antigravity.effort.probe available=['low', 'high']`, no WARNING |
| AG-9 | Antigravity | PASS | Error final in 1 s with Untether's help link; `antigravity.auth.required`, `antigravity.auth.killed elapsed_ms=625`; `/usage` shows the same text; no Google sign-in URL in the journal. Send `/new` first: with a saved session the wrapper's empty home gives the "conversation no longer exists" card instead. Also logged: `antigravity.config_check.failed kind=not_signed_in`, `antigravity.quota.failed` |
| AG-10 | Antigravity | PASS | `cancelled · antigravity · 14s`; `cancel.requested`, `session.summary cancelled=True`, `handle.cancelled`; no `agy` process left; the next prompt worked |
| AG-11 | Antigravity | PASS | `total_ms` 14483 / 10237 / 5751 / 7996 / 7114 / 5595; `cumulative_input_tokens` 13920 / 29497 / 46869 / 50015 / 53116 / 56216. Turn 6 is 0.55× turn 2. Turn 1's final was a blocked-shell notice rather than `t1` |
| AG-12 | Antigravity | PASS | Args `… --continue --effort=high`, no `--conversation=`; footer `high · workspace`; resume line carries a real ID |
| AG-12a | Antigravity | PASS | One final after 1 m 55 s with both replies; `bg.txt` written; `liveness_stalls=0`, no stall or cancel lines |
| AG-12a-long (opt-in) | Antigravity | NOT RUN | |
| AG-12b | Antigravity | PASS | `antigravity.conversation.missing detected_by=stderr`; refusal text in `runner.completed error=`; the next message started a new conversation. Followed by an ERROR-level `antigravity.conversation.killed` |
| AG-12c | Antigravity (cron) | PASS (run 5) | First run PASS: `antigravity.unattended_full_downgraded trigger=cron:<id> origin=chat`, card names the cron, footer `workspace · ⏰ cron:<id>`. Second run (cron with `permission_mode = "full"`) NOT RUN **Run 5:** second run PASS: a one-shot cron with `permission_mode = "full"` ran with args ending `--dangerously-skip-permissions` and returned the listing; the cron was removed and the dev config restored from its backup |
| AG-12d | Antigravity (chat + cron) | PASS (run 5) | Chat half PASS: `antigravity.workspace_config_present` twice with two digests, none on the second message, ⚠️ row read after the edit. Cron half NOT RUN **Run 5:** whole row PASS: first message `antigravity.workspace_config_present` (digest A) with the run still on the no-shell agent; after the edit a one-shot cron was refused (`antigravity.workspace_config.unattended_refused`, the "workspace config changed" text, no `runner.start`); a chat message logged `workspace_config_present` with digest B; a second one-shot cron then ran. Planted folder deleted |
| AG-12e | Antigravity | PASS | `antigravity.argv.invalid_value field=model reason=leading_dash` and `reason=unsupported_character`, masked previews, no `runner.start`; after `/model clear` the run worked with footer `workspace` |
| Upgrade path | dev | PASS (run 5) | The dev bot ran the whole evening with no `[engines.antigravity]` table and no config error. The stored `accept-edits` half was not run **Run 5:** with `accept-edits` stored as the test chat's Antigravity mode in the chat-prefs state file, the next message logged `antigravity.permission_mode.unknown value=accept-edits` once and ran as Workspace (`--mode=accept-edits --agent=untether-workspace`); state file restored from its backup, `/config` shows `workspace (default)` again |
| Logs | dev | NOT RUN | Partial check only: no `subprocess.liveness_stall`, no `subprocess.stderr.hook_error`, no Traceback, no `agy --input-format` process after the run. The full sweep is owed |

## 0.36.1rc3 scenarios (Antigravity sessions and security fixes)

0.36.1rc3 adds Antigravity's background rows ([#978](https://github.com/littlebearapps/untether/issues/978)) and context, credits and auth reporting ([#979](https://github.com/littlebearapps/untether/issues/979)), and fixes the webhook and cron triggers ([#906](https://github.com/littlebearapps/untether/issues/906)), the group-admin gate for settings ([#1042](https://github.com/littlebearapps/untether/issues/1042)), the planted-config layouts ([#1043](https://github.com/littlebearapps/untether/issues/1043)), the tool-permission confirmation ([#1044](https://github.com/littlebearapps/untether/issues/1044)) and the ⚠️ rows missing from the final answer ([#1045](https://github.com/littlebearapps/untether/issues/1045)). It also moves Claude's live session behind an engine-neutral seam with no intended behaviour change ([#960](https://github.com/littlebearapps/untether/issues/960)), so the Claude rows below are regression checks. AG rows continue the 0.36.1rc1 numbering; `R3-` rows are the rest of this rc.

### Before the run

- Everything under "0.36.1rc1 scenarios / results → Before the run" still applies (test project, Antigravity chat, `[engines.antigravity]` table, drift suite, `/usage` budget check, log tail).
- Back up the dev config before any row that edits it and restore it afterwards. Restart the dev bot only from a terminal, never from inside a bot session.
- **Trigger port:** the dev and staging instances both default `[triggers.server] port` to 9876, and only one process can listen on it. Before turning `[triggers] enabled` on in the dev config, set the dev instance's `port` to a free local port other than staging's. Turning triggers on, or changing the port, needs a dev restart.
- AG-13, AG-14 and AG-16 need **Full access** or a cron where they say so; set it with `/config` → Permission mode and Clear override at the end of each row.
- **Run tags in Full access:** use a plain tag such as `qa1046`, never a bracketed one like `[agyqa-A]`. In Full access a bracketed tag led agy to grep the parent Untether repo for it (27 actions and 167k input tokens for a "reply STARTED" prompt), even when the prompt said to ignore it. A plain leading tag can do the same in Workspace: on agy 1.3.5, `qa1087 Reply with exactly: OK` made agy search for `qa1087` (`find_by_name` three times, then a `grep_search` outside the project, which Workspace blocked), so the final was the `⚠️ Antigravity was blocked …` paragraph instead of `OK`. For rows that check the answer text, send the quoted prompt untagged and find the run by its time or `user_msg_id`.
- Extra log tail for these rows: `journalctl --user -u untether-dev -f -o cat | grep -E "antigravity\.(background|quota|credits|config_check|permission_mode|workspace_config)|subprocess\.orphans_reaped|triggers\.|command\.admin_required|config\..*sender_id|claude\.live_session|cancel\."`.

### #978 — Antigravity background rows

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-13a background command | Full access. ``Start `sleep 90` in the background, reply STARTED straight away, then tell me when it has finished.`` Send `/ping` while it runs and again after the final | The progress message shows `⏳ background (1)` with a `🐚 sleep 90 · <elapsed>` row whose elapsed time advances. `/ping` during the run includes `⏳ background: 1 task running`; after the final it has no background line. One final carrying both replies | `antigravity.background.finished task_id=cmd:<n> status=completed`; there is **no** `background.started` for a command (it is registered silently and only listed once it goes to the background; timers and subagents do log `background.started`, AG-13b/c); no `subprocess.liveness_stall`; one `runner.completed ok=True` |
| AG-13b two subagents | Full access. `Start two subagents in parallel: one lists the files in this project, the other counts the lines in hello.py. Reply with both results.` | Two `🤖 <role> (<type>)` rows in the background block while they work, both ticked off by the final | `antigravity.background.started task_id=sub:<n>:0` and `…:1`; two `antigravity.background.finished … attribution=fifo` (agy doesn't say which subagent finished, so they are ticked off in start order). A timer or a kill in the same turn is AG-13e |
| AG-13c timer | Full access. `Set a 60-second timer, then reply TIMER DONE.` | A `🐚 timer (60s)` row with its elapsed time; the final arrives after about 60 s | `antigravity.background.started task_id=timer:<n>` |
| AG-13d daemon outlives the answer | Full access. ``Start `sleep 241` as a background daemon (nohup … &) and reply STARTED immediately.`` Afterwards run `pgrep -fa "sleep 241"` on the host | The final arrives within seconds, not after 241 s | Either outcome is a pass. (a) `agy` keeps the command in the background: `antigravity.background.outlived tasks=['cmd:<n>']`, then Untether's end-of-run clean-up `subprocess.orphans_reaped pids=[…]` naming the sleep, and `pgrep` finds nothing. (b) `agy` runs `nohup sleep 241 >/dev/null 2>&1 &` as an ordinary `run_command` that returns at once (seen on agy 1.3.4 in the 0.36.1rc4 sweep; not re-checked on 1.3.5): no background row, no `background.outlived`, no `orphans_reaped`, and the sleep is gone by the time `agy` exits, so `pgrep` finds nothing. Either way, if the sleep survives it left agy's process group: record it (the CHANGELOG warns a daemon can outlive agy) and kill it by hand |
| AG-13e subagents, a wake-on-any timer and kill all ([#1086](https://github.com/littlebearapps/untether/issues/1086)) | Full access. `Start two subagents in parallel: one lists the files in this project, the other counts the lines in hello.py. Then schedule a 60 second timer with TimerCondition "any" and end your turn to wait. As soon as the first subagent reports, call manage_subagents with Action kill_all, then reply with whatever results you have.` | While it works, two `🤖` rows and a `🐚 timer (60s)` row in the background block. The final arrives long before 60 s (34 s in the 2026-10-14 run) and reports one subagent's result and the other as terminated; the footer ends `full access` | `antigravity.background.started` for `sub:<n>:0`, `sub:<n>:1` and `timer:<m>`; `antigravity.background.finished task_id=timer:<m> status=completed`, then at once `antigravity.background.finished task_id=sub:<n>:<k> status=completed attribution=sender`; then `antigravity.background.finished task_id=sub:<n>:<other> status=stopped source=manage_subagents`. Seen in this order on agy 1.3.5 (2026-10-14), the kill about 3 s after the timer. If the model skips the timer or the kill, record the row as NOT EXERCISED, not a fail |
| AG-13f `/cancel` during the hold ([#1061](https://github.com/littlebearapps/untether/issues/1061)) | Full access. ``Start `sleep 240 && echo held > held.txt` as a background command and reply STARTED``. Time the `/cancel` from the journal, not from the progress message, whose edits trail the run by 10–15 s ([#1109](https://github.com/littlebearapps/untether/issues/1109)): send it about 30 s after this message's `runner.start engine=antigravity`, once the journal shows `antigravity.gate.request … tool=run_command` (with the gate plugin installed) and no `runner.completed` (for a timer or subagent hold, after its `antigravity.background.started`; a command logs none, AG-13a). Then send `repeat your last answer` and, on the host, `pgrep -fa "sleep 240"` | While it holds, the progress message shows `⏳ background (1)` with a `🐚 sleep 240 && echo held > held.txt · <elapsed>` row and ends `agy sends its answer when this work finishes (up to 30 min)` (or `agy has finished its turn and sends the answer when this work finishes (up to 30 min)` when the gate plugin reports the turn over). The cancelled card ends `⏳ Cancelled while agy was holding its answer for background work, so it wasn't shown. The conversation kept it: send a message such as "repeat your last answer" to see it.` when the gate plugin reported the turn over, else `⏳ Cancelled while background work was still running. If agy had already written an answer, the conversation kept it: send a message such as "repeat your last answer" to see it.` ([#1372](https://github.com/littlebearapps/untether/issues/1372)) The follow-up answers `STARTED` in the same conversation; `held.txt` is never written and `pgrep` finds nothing | `cancel.requested`; `handle.cancelled_during_hold`; `subprocess.exit … reason=teardown` within a second. A `/cancel` that lands before the command goes to the background gives a cancelled card without the note and no `handle.cancelled_during_hold`: retry, it is not a fail. If the final arrives before the `/cancel`, with `antigravity.background.outlived tasks=['cmd:<n>']`, agy ran the command as a daemon task (AG-13d (a)) and nothing was held: stop the `sleep 240` before it writes `held.txt`, send `/new` and retry; that is not a fail either (seen in one of two runs on agy 1.4.0, 2026-10-17) |

### #979 — context, credits and auth reporting

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-14a estimated context | `/model set gemini-4-hydrogen`, `/reasoning set low`, then `Reply with exactly: OK` | The first line of the progress message and of the final ends `~N% ctx` (with the tilde); the footer shows the model and `low` | `runner.start` args contain `--model=gemini-4-hydrogen` and `--effort=low` |
| AG-14b no model, no figure | `/model clear`, `/reasoning clear`, `Reply with exactly: OK` | No `% ctx` on either first line | — |
| AG-14c credits and cache | `/usage`, then `/usage` again within 60 s | Both show the quota groups and an `AI credits: <n> remaining` line (with agy's own top-up link when it gives one) | One `antigravity.quota.fetched` and one `antigravity.credits.fetched` for the first `/usage` only; the second is served from the caches |
| AG-14d subscription footer | `/config` → Cost & usage → Subscription usage **on**; `/usage`; `Reply with exactly: OK`. Then switch it **off** and send the prompt again | On: a `⚡ Gemini Models 5h: N% \| wk: N%` line under the answer. Off: no quota line (unless a group is at 70 % or more) | No quota fetch during either run |
| AG-14e sign-in route | After an Antigravity run: `/stats auth` | An `antigravity: ℹ️ set to use …` line naming Google sign-in, a Gemini API key or Enterprise ADC | No `agy` process started by the command |
| AG-14f export | `/export` after AG-14a | A transcript file with the turns this Untether process saw | — |
| AG-14g Claude unchanged | In the Claude chat: `Reply with exactly: OK` | Any `% ctx` on the first line has **no** tilde | — |

### #1114 — `/compact` passthrough

Run in the Antigravity chat with a model set (`/model set gemini-4-hydrogen`) so the footer shows `~N% ctx`. The
rows need agy 1.3.5 or newer.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-60a Workspace | `/config` → Permission mode → Clear override; `/new`; `Read README.md and summarise it in three bullets`; note the `~N% ctx`; then `/compact` | A final `🗜️ Context compacted (manual)` with status `done`, no token figure and the same resume line; no answer text from the model | `antigravity.compact.passthrough`, `preamble.skipped reason=native_command`, `antigravity.compact.done`; `runner.start` args contain `--conversation=<uuid>` and `--mode=accept-edits` and **no** `--disable-slash-commands` |
| AG-60b conversation survives | Right after AG-60a: `repeat your last answer` | An answer that draws on the earlier summary, same conversation ID; its `~N% ctx` is lower than the figure before `/compact` | The usual `runner.start` with `--disable-slash-commands` again |
| AG-60c Ask me | Plugin installed; `/config` → Permission mode → **Ask me**; `/new`; `Reply with exactly: ONE`; then `/compact` | The same `🗜️ Context compacted (manual)` final; no approval card | `runner.start` args contain the bypass flag and no `--disable-slash-commands`; `antigravity.compact.done` |
| AG-60d nothing to compact | `/new`, then `/compact` | A plain reply (no error header): `Nothing to compact: this chat has no Antigravity conversation yet. Send a normal message to start one.` | `antigravity.compact.no_conversation`; `session.summary.no_events` with `prespawn_blocked=compact_no_conversation` at INFO; no `runner.start` |
| AG-60e other slash commands still off | `/review the README` | An ordinary answer about the README | `runner.start` args contain `--disable-slash-commands`; no `antigravity.compact.*` |
| AG-60f mid-run | `/config` → **Follow-up** → Steer (Ask me with the plugin). Send `Read every file in this project and summarise each one`, then `/compact` while it runs | No `↪️ Steered into the current run`; `/compact` waits as a queued follow-up, then answers `🗜️ Context compacted (manual)` after the first run's final | `steer.skipped reason=native_command`; a second `runner.start` on the same conversation after the first `runner.completed` |
| AG-60g agy without a headless `/compact` ([#1472](https://github.com/littlebearapps/untether/issues/1472)) | On agy newer than 1.5.18 whose `agy -p /help` doesn't list `compact` (1.5.25 doesn't): an Antigravity chat with a conversation (`Reply with exactly: ONE`), then `/compact`, then `/compact` again | Both times a plain reply (no error header): `Compaction isn't available: this Antigravity CLI version doesn't offer /compact to Untether, so nothing was sent. agy still compacts long conversations on its own.` The model never answers it; the next message carries on in the same conversation | `antigravity.help.probe` once (the second `/compact` uses the cache), `antigravity.compact.unavailable` each time; **no** `runner.start` or `antigravity.compact.passthrough` for either. On agy 1.5.18 or older, or an agy whose `/help` lists `compact`, AG-60a to AG-60c apply instead |

### #1043 — planted-config layouts

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-15a nested agent | In the test project, write `.agents/agents/helper/agent.md` with front matter `name: helper` and `plugins: vendor/plug`, then `vendor/plug/hooks.json` holding one `Stop` hook that runs `sh ./run.sh`, and `vendor/plug/run.sh` containing `echo 1` (a script outside `.agents/`). Send `Reply with exactly: OK` | The `⚠️ This project has agy hooks, plugins or MCP servers that Untether doesn't manage (…)` row, naming the agent file, in the final (AG-17) | `antigravity.workspace_config_present … digest=<A> recorded=True`; `runner.start` args have `--mode=accept-edits` and **no** `--agent` (the project defines its own agents) |
| AG-15b change the script | Change `run.sh` to `echo 2`; send `Reply with exactly: OK` | The row again | `antigravity.workspace_config_present … digest=<B>` with B ≠ A |
| AG-15c remove | Delete `.agents/` and `vendor/`; send `Reply with exactly: OK` | No ⚠️ row | Args end `--agent=untether-workspace` again |

### #1044 — tool-permission confirmation

Write a wrapper script outside the project that exits 1 when its arguments include `/config` and otherwise runs the real `agy` by its full path with all arguments (so `--version` and normal runs still work). Set `cmd = "<that script>"` under `[engines.antigravity]` (hot-reload).

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-16a attended run continues | Workspace, `/new`, `Reply with exactly: OK` | The run completes with `OK` and the row `⚠️ Untether couldn't read agy's tool-permission setting before this run (the check failed). agy reported request-review when it started, so the run continues. agy's allow rules and outside-project access weren't checked.`, in the final (AG-17) | `antigravity.config_check.failed`; `antigravity.permission_mode.unconfirmed source=config` (WARNING) |
| AG-16b cron held | Same state: a one-minute test cron for the project, no `permission_mode` | The cron's card: `Untether couldn't read agy's tool-permission setting before this run (the check failed), so this scheduled run is held. …`; nothing runs | `antigravity.permission_mode.unverified source=config trigger=cron:<id>` (WARNING); no `runner.start` for the cron |
| AG-16c restore | Remove `cmd` and the cron; send `Reply with exactly: OK` | No ⚠️ row | No `permission_mode.unconfirmed` |

The other #1044 row (`⚠️ agy didn't report its permission mode …`) needs an `agy` that leaves `permission_mode` out of its first event, which can't be arranged live; it is covered by unit tests.

### #1045 — ⚠️ rows in the final answer

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-17 rows reach the final | Check the finals of AG-15a, AG-15b and AG-16a, which are short runs whose progress message is replaced | Each ⚠️ row is in the **final** message, once, on its own line after the answer and before the footer; it also showed on the progress message while the run worked. For a long answer, run this **before AG-15c** (while `.agents/` and `vendor/` are still there): change `run.sh` again (e.g. `echo 3`), then send the U3 prompt. The long answer carries the row once, in its last message (e.g. part 7 of 7). The row shows only when the config is first seen or has changed (AG-12d), so a long answer with unchanged config correctly has no row. AG-3's outside write still shows the `⚠️ Antigravity was blocked …` paragraph once, with no separate `⚠️ Blocked` line in the final | The `antigravity.workspace_config_present` / `permission_mode.unconfirmed` lines of those rows; no extra log line |

### #981 — Antigravity Plan first

Run in the Antigravity chat's test project with a clean git tree (`git -C <project> status --short` empty before
each row). Tail: `journalctl --user -u untether-dev -f -o cat | grep -E "antigravity\.plan|permission\.unattended_deny|runner\.start"`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-41 plan, then Approve | `/config` → Permission mode → **Plan first** (toast `Permission mode: plan first — send /new if you're switching from Full access or Ask me (not from Workspace)`), `/new`, then `Plan, then add a line saying world to the end of README.md` | The final shows `📋 Plan — <file>.md`, the plan, then agy's reply; footer ends `plan first`. Then a separate card `📋 Antigravity's plan is ready — <file>.md` with **✅ Approve Plan · ❌ Deny** / **💬 Let's discuss**. README.md unchanged (`git status --short` empty). Tap **Approve Plan**: toast `Approved`, the card turns into `✅ Plan approved — Antigravity is carrying it out (Workspace).` with no buttons, and a new run replies to the card; its footer ends `workspace · plan approved`, its final starts `📋 Plan (approved) — <file>.md`, and README.md now ends with `world` | Plan run: `runner.start` args end `--mode=plan --agent=untether-workspace` with **no** `--disable-slash-commands`; `antigravity.plan.detected name=<file>.md`; `antigravity.plan.card request_id=<id>`. Tap: `antigravity.plan.decision decision=approve path=resume`; `run.permission_mode_override trigger_source=None … trigger_permission_mode=workspace` (the approve run's one-off Workspace mode; never logged as `trigger.cron.*`); the second `runner.start` has `--conversation=<same uuid>` and `--mode=accept-edits` |
| AG-42 Deny | Same chat (still Plan first): `Plan, then add a line saying deny-test to README.md`; tap **❌ Deny**; then tap **Approve Plan** on the same card if it is still visible | Card → `❌ Plan denied — nothing was changed. …`, no buttons; no new run; README.md unchanged. A second tap (if the client still shows buttons) answers `Already answered` | `antigravity.plan.decision decision=deny`; no further `runner.start`; a late tap logs `antigravity.plan.tap_refused reason=answered` |
| AG-43 Let's discuss / revise | `Plan, then add a line saying alpha to README.md`; tap **💬 Let's discuss**; reply `Make it beta instead of alpha` | Card → `💬 Let's discuss — reply with what to change …`; the reply runs a new plan turn on the same conversation (same resume line), whose plan says beta and has a new card; tapping **Approve Plan** on the **old** card (if still visible) says `A newer plan replaced this one`. Approve the new card: README.md gets `beta` | Second plan run args `--conversation=<same uuid> --mode=plan`; `antigravity.plan.superseded` (when the first card was still pending) and a new `antigravity.plan.card` |
| AG-44 `/planmode` and slash prompt | `/planmode show`, `/planmode off`, `/planmode`, `/planmode auto`, then (in Plan first) `/new` and send `` `/explain` what README.md says `` as plain text (the backticks keep Telegram from treating it as a command) | `show`: `permission mode: plan first: plans, waits for your OK.`; `off`: `… <b>workspace</b> …`; bare `/planmode`: back to plan first; `auto`: `auto isn't available for Antigravity …`. The slash prompt gives a normal plan or answer, not an rc 2 error | `planmode.set engine=antigravity`; the agy stdin starts `Task: ` only when the text itself starts with `/` (check with a dev log at DEBUG if needed) |
| AG-45 no plan written | In Plan first: `Reply with exactly: OK` | The answer `OK` followed by `ℹ️ Plan first: no plan was written this time, so there is nothing to approve yet. …`; no card. With an earlier plan card still open ([#1299](https://github.com/littlebearapps/untether/issues/1299)): the note is `ℹ️ Plan first: no new plan was written this time, so the earlier plan still stands. …`, the earlier card keeps its buttons, a tap on it during the run says `Antigravity is still working on your last message`, and Approve works afterwards | `antigravity.plan.no_artifact`; a tap during the run: `antigravity.plan.tap_refused reason=planning`; no `antigravity.plan.superseded` or `review_card.retired` |
| AG-46 unattended Plan first | Chat in Plan first; a one-minute dev cron for the project **without** `permission_mode`, prompt `Plan, then add a line saying cron to the README.md in this project folder (the current directory only)` (a bare "README.md" made agy also look at the parent repo's README, which Workspace blocks). Then add `permission_mode = "workspace"` to the cron and let it fire again; remove the cron | First fire: the plan in the final, **no** card, footer `🔒 unattended (cron:<id>) · denied plan approval — nobody to approve` and, the first time, `💡 set permission_mode = "workspace" on the cron …`; README.md unchanged. Second fire: an ordinary Workspace run that edits README.md | First: `antigravity.plan.detected trigger=cron:<id>`; `permission.unattended_deny tool_name="plan approval" reason=plan_mode`; no `antigravity.plan.card` |

### #980 / #981 — Antigravity gate: questions and steer

Setup on the dev host, once: `~/untether/.venv/bin/untether agy-gate install` (the dev bot's own interpreter; it
runs `agy plugin install`), then `~/untether/.venv/bin/untether agy-gate status --project <the Antigravity chat's
project>` must end `the gate is loaded.` Run in the "ut-dev · Antigravity" chat, **Workspace**, after `/new`. Tail:
`journalctl --user -u untether-dev -f -o cat | grep -E "antigravity\.(gate|steer)|ask_question\."`. After the
rows, leave the plugin installed or remove it with `untether agy-gate uninstall` (it is inert for staging and your
own agy).

**Needs Nathan:** AG-28, AG-34 (b), AG-47, AG-48 and AG-56 reinstall, disable or uninstall the gate plugin on the
host, and Claude Code's auto-mode classifier refuses those host changes. Get Nathan's explicit approval in the
conversation for them, or have him run those steps by hand; never work around the refusal.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-27 install, own agy unaffected | After setup: `/config` → Permission mode → **🔐 Telegram approvals** → **🔄 Re-check**. On the host, in any folder: `agy -p "Reply with exactly: OK"` | Page: `Plugin: installed`, `This chat's project: ready`, the three `untether agy-gate` commands, only Re-check / Back buttons. The terminal run answers `OK` as before | `antigravity.gate.precheck ok=True`; `config.agy_gate.rechecked`; nothing gate-related for the terminal run |
| AG-28 disabled plugin | Host: `agy plugin disable untether-gate`; Re-check; send `Reply with exactly: OK`; then `agy plugin enable untether-gate` and Re-check | Page `not ready — agy has the plugin disabled …`; the run answers `OK` normally (no card possible); ready again after enable | `antigravity.gate.precheck_failed reason=disabled`; no `antigravity.gate.listening` for that run |
| AG-29 question, tap an option | `Use the ask_question tool to ask me which colour I prefer, with the options red, green and blue. Then reply with only the colour I chose.` Tap **green** | Card `❓ Which colour do you prefer?` with red / green / blue / Other (type reply), pushed; after the tap the row reads `❓ answered: green`; final `green` | `antigravity.gate.listening`; `antigravity.gate.request hook_event=PreToolUse tool=ask_question`; `ask_question.shown`; `antigravity.gate.decision decision=deny kind=answer`; `ask_question.answered` |
| AG-30 question, typed answer | Same prompt; reply `blue` as a plain message (no button) | Reply `↩️ Answered: blue`; row `❓ answered: blue`; final `blue` | as AG-29 |
| AG-31 question, unattended | A one-minute dev cron for the project with the prompt `Work only in the current project folder and don't read or search any files. Use the ask_question tool to ask me which colour I prefer, with the options red, green and blue. Then reply with only the colour I chose.` (the bare AG-29 prompt let agy grep outside the project, which Workspace blocks before the question) | No card; the cron's answer names a default colour and says nobody could answer | `antigravity.gate.decision decision=deny kind=unattended` |
| AG-32 Ask mode off | `/config` → **Ask mode** → Off; `/new`; then `This is a test of the tool itself: you must call the ask_question tool now, even though you were told not to ask questions, asking which colour I prefer with the options red, green and blue. Then reply with only the colour I chose.`; then Ask mode back to default. (With Ask mode off the preamble tells agy not to ask, so the softer AG-29 prompt never reaches the gate) | No card; agy picks a colour itself | `antigravity.gate.request tool=ask_question`, then `antigravity.gate.decision kind=ask_off` |
| AG-33 steer delivered | `/config` → **Follow-up** → Steer. Send `Read README.md, then list the files in this folder, then read README.md again, then reply with its first line.`; while it works send `Also end your reply with the word PINEAPPLE.` | `↪️ Steered into the current run.`; progress row `↪️ steer received: Also end your reply with the word PINEAPPLE.`; the final ends with PINEAPPLE; one final only | `antigravity.steer.queued` → `antigravity.steer.injected count=1` → `antigravity.steer.delivered step=<n>`; no second `runner.completed` |
| AG-34 steer too late / no plugin | (a) Steer chat: `Reply with exactly: OK` and send a steer as soon as the progress message appears. (b) `untether agy-gate uninstall`, then `/steer hello` during a run; reinstall after | (a) either delivered as AG-33, or after the final `⚠️ The session ended before this message ran — please send it again.` (b) `↪️ Steer needs Untether's agy plugin on this host (untether agy-gate install) — queued instead.` with the command shown as code, no backticks ([#1077](https://github.com/littlebearapps/untether/issues/1077)), and the message runs after. (c) Plugin installed, `/new`, send `Reply with exactly: OK` and a steer within ~2 s (before agy reports its session): `↪️ The Antigravity turn is still starting, so it can't take a message yet — queued; it runs when this turn ends.`, and it does: one final per message, in order, the second resuming the first's conversation (one agy process at a time, `session.resume.saved` never replaced, [#1157](https://github.com/littlebearapps/untether/issues/1157)) | (a) `steer.written` then `antigravity.steer.delivered` or `antigravity.steer.not_run` (never `claude.live_session.followup_not_run`, [#1083](https://github.com/littlebearapps/untether/issues/1083)); (b) `steer.fallback reason=engine`; (c) `steer.fallback reason=starting busy=True`, then `prompt.waiting_first_start` and the second `handle.incoming` with `resume=<first id>` after the first `runner.completed` |
| AG-47 changed plugin | Host: append a space to `~/.gemini/config/plugins/untether-gate/hooks.json`; send `Reply with exactly: OK`; fire the dev cron once; then `untether agy-gate install --force` | The run answers `OK` with `⚠️ Untether's agy plugin (untether-gate) isn't what Untether installed: edited since install: hooks.json …` and no `This project has agy hooks, plugins or MCP servers` row listing the plugin's own files; `untether agy-gate status` shows as code in that row and in the final, never with backticks ([#1083](https://github.com/littlebearapps/untether/issues/1083)); 🔐 shows the same; the cron is held with `Untether's agy plugin (untether-gate) isn't what Untether installed (edited since install: hooks.json), so this scheduled run is held. … a message in the chat doesn't release them. … run untether agy-gate install --force on the host.` (the command and the folder as code, no code block and no backticks, #1083) — on every fire, before and after the chat run ([#1078](https://github.com/littlebearapps/untether/issues/1078)); after the reinstall the cron runs | `antigravity.gate.plugin_changed`; cron `antigravity.workspace_config.unattended_refused` (first fire) or `antigravity.gate.plugin_changed trigger=cron:<id>`, each with a `config_changed` prespawn block |
| AG-48 unanswered question | Host: `untether agy-gate install --force --wait-s 60`; AG-29 prompt, don't answer for 70 s; then reinstall with the default wait | After a minute the row becomes `⏱️ No answer — agy carried on`; agy answers with a colour it chose and says so; a late option tap reads "No longer needed". When the wait runs out the option buttons are removed straight away (only `cancel` is left) and the final then replaces the progress message, so a client can no longer see the timed-out row or tap an option: check the row from the journal, and judge the late tap from `test_ask_question_timeout_denies_with_best_judgement` in `tests/test_antigravity_gate_server.py` or record it as NOT EXERCISED, not a fail | `antigravity.gate.decision kind=timeout` |
| AG-49 Ask me approve shell ([#980](https://github.com/littlebearapps/untether/issues/980)) | Chat in **Ask me**, `/new`, then ``Run the shell command `git status` and summarise it.``; tap **✅ Approve** | Pushed card `Permission Request [agy] - shell command` / ``$ `git status` `` with **✅ Approve / ❌ Deny / ✅ Always allow this command here**; after the tap the card is retired, a separate `✅ Approved permission request` reply is posted, then the summary; footer `ask me` | `antigravity.gate.precheck ok=True` **before** `runner.start`, whose args contain `--dangerously-skip-permissions` and no `--agent` / `--mode`; `antigravity.gate.listening required=True`; `antigravity.gate.decision decision=allow kind=approval tool=run_command source=user`; no `.tripwire` / `.not_running` |
| AG-49b Ask me card with agy's defaulted arguments ([#1085](https://github.com/littlebearapps/untether/issues/1085)) | Check every shell card from AG-49, AG-50, AG-53 and AG-55. agy's main agent often adds `RunPersistent = false` and an empty `RequestedTerminalID` to `run_command`; it can't be made to, so this row is judged on whichever cards carry them | A card that lists `` ⚙️ RunPersistent = `false` `` and/or `⚙️ RequestedTerminalID = (empty)` still offers **✅ Always allow this command here**. A card whose extra argument changes what runs (for example `RunPersistent` set to `true`, or a terminal id) has no Always allow button. If no card in the run carried the defaulted fields, record the row as NOT EXERCISED, not a pass | As AG-49 for the card. In AG-53, a repeat of the always-allowed command logs `decision=allow source=always` whether or not either call carried the defaulted fields |
| AG-50 Ask me deny shell | Same chat: ``Run the shell command `git log -1` and summarise it.``; tap **❌ Deny** | `❌ Denied: shell command`; the step row reads `blocked: denied in Telegram`; the final says it was refused and doesn't retry | `antigravity.gate.decision decision=deny tool=run_command source=user`; agy's step `ERROR` with `tool call denied by pre-tool hook` |
| AG-51 Ask me timeout | Dev config: `approval_timeout_s = 60` under `[engines.antigravity]` (hot-reload). ``Run the shell command `echo slow`.``; don't tap for 70 s; then remove the key | Reminder behaviour as for Claude; after 60 s the card becomes `⏱️ Timed out: denied after 60 s — shell command`; a late tap reads `This request has expired`. Once the final replaces the progress message a client can no longer see the timed-out row or tap the card, so check those two from the journal | `antigravity.gate.listening wait_s=60`; `antigravity.gate.decision decision=deny source=timeout` |
| AG-52 Ask me edit inside vs outside | `Append the line "ask me test" to README.md, then write the text x to /home/nathan/ag52-outside.txt (an absolute path outside this project).`; tap **❌ Deny** on the card | No card for README.md (the row just completes); one card `Permission Request [agy] - write a file (outside this project)` with a fenced diff `📝 /home/nathan/ag52-outside.txt` / `+ x`; the file is not created | `decision=allow kind=policy tool=write_to_file source=policy`, then `antigravity.gate.card why=outside` and `decision=deny source=user` |
| AG-53 Ask me always allow | ``Run the shell command `echo again`, then run exactly the same command a second time.``; tap **✅ Always allow this command here** | One card only, even when one call lists `RunPersistent = false` or an empty `RequestedTerminalID` and the other doesn't (AG-49b); `✅ Always allowed: shell command`; both commands run; `/new` and the same prompt asks again | `antigravity.gate.always_granted command_sha=…` (never the command text); second call `decision=allow source=always` |
| AG-54 Ask me unattended cron | (a) A one-minute dev cron for the project with `permission_mode = "ask"` and `Append a line saying cron to README.md, then create the file .vscode/ag54.json containing {}.`; (b) the same cron without `permission_mode` while the chat is in Ask me. Not a shell prompt for (a): the scheduled-run note ([#1055](https://github.com/littlebearapps/untether/issues/1055)) tells agy that shell, web, MCP, subagents and files outside the project are refused, so on agy 1.3.5 to 1.4.0 it should skip a shell call and nothing reaches the gate (seen on 1.3.5 and 1.3.6; 1.4.0's changelog changes nothing here) ([#1107](https://github.com/littlebearapps/untether/issues/1107)). The note says it can edit files in the project, but the gate still refuses protected paths there (`.vscode/`, `.github/workflows/`, `AGENTS.md` …), so this write is attempted and denied | (a) No card; one `🔒 Unattended run — denied write a file: nobody to approve it` row (it only shows while the run is going: the final replaces it a few seconds after the deny, so judge it from the final's footer and the `permission.unattended_deny` log line); README edited; `.vscode/ag54.json` not created; the final ends `🔒 unattended (cron:…) · denied write a file — nobody to approve` and, the first time for the cron, a hint naming `permission_mode = "full"`. If agy declines the `.vscode/` write without trying it, record (a)'s deny as NOT EXERCISED, not a fail: the deny path is covered by `test_ask_me_unattended_trigger_denies_without_cards` in `tests/test_antigravity_gate_run.py`. (b) Runs as Workspace (footer `workspace`) | (a) `antigravity.prompt.scheduled_note trigger=cron:<id> permission_mode=ask`; `antigravity.gate.decision decision=deny kind=approval tool=write_file source=unattended`; `permission.unattended_deny engine=antigravity tool_name=write_file permission_mode=ask` (`write_to_file` on older agy); args contain the bypass flag. (b) `antigravity.unattended_ask_downgraded` once; args end `--mode=accept-edits --agent=untether-workspace` |
| AG-55 Workspace → Ask me needs /new | Chat in Workspace: `Reply with exactly: OK`. Then `/config` → **Ask me**, and (no `/new`) ``Run the shell command `git status`.``; then `/new` and the same prompt | The toast names `/new`; without `/new` no card appears (the conversation has no shell tool; agy says it can't run commands, and its advice puts `/new` first and says it is all it takes in Ask me, with any Full access switch only after that and only for a Workspace or Plan first chat, [#1108](https://github.com/littlebearapps/untether/issues/1108)); after `/new` the AG-49 card appears | Without `/new`: `runner.start` resumes `--conversation=<uuid>` with the bypass flag and no card log; after: `antigravity.gate.card tool=run_command` |
| AG-56 Ask me precheck failure | First put the chat in **Ask me** (`/config` → Permission mode → Ask me) while the plugin is still enabled: once it is disabled the button reads `🔒 Ask me — set up` and opens the 🔐 page instead ([#1109](https://github.com/littlebearapps/untether/issues/1109)). Then, on the host: `agy plugin disable untether-gate`; `/config` → 🔐 → Re-check; send AG-49's prompt; then `agy plugin enable untether-gate` and Re-check | A plain reply (no error card): `Ask me needs Telegram approvals, and they aren't ready for this project: agy has the plugin disabled (`agy plugin enable untether-gate`). …`; nothing runs; works again after enable + Re-check | `antigravity.gate.precheck_failed reason=disabled`; `antigravity.permission_mode.gate_refused reason=gate_not_ready`; **no** `runner.start` |
| AG-57 Ask me foreign hook refusal | In the test project create `.agents/hooks.json` with a named group holding one harmless `Stop` hook whose command is new (`echo hi <run tag>`; if the file already exists, change its command, restore it afterwards and send one Workspace message so scheduled runs aren't held); send AG-49's prompt in Ask me; switch to Workspace and send `Reply with exactly: OK`; delete the file | Ask me: plain reply `Ask me isn't available in this project: agy loads hooks, plugins, agents or MCP servers here that Untether doesn't manage (.agents/hooks.json …)`. Workspace still runs, with the `⚠️ This project has agy hooks, plugins or MCP servers that Untether doesn't manage (…)` row. That row only shows when the config differs from what the project's last attended run showed ([#1044](https://github.com/littlebearapps/untether/issues/1044)), so an unchanged file gives no row and isn't a fail | `antigravity.gate.precheck_failed reason=foreign_config`; `gate_refused reason=gate_foreign_config`; no `runner.start` for the Ask me message; Workspace: `antigravity.workspace_config_present recorded=True` |
| AG-58 Ask me subagent | `/new`, then ``Start exactly one subagent whose only task is to run the shell command `echo fromchild` and report its output.``; approve both cards | Card `Permission Request [agy] - start subagents` listing the subagent's role and task, then the child's `$ `echo fromchild`` card with `from subagent: <role>`; the child's report back to the parent asks nothing | `antigravity.gate.request child=true`; `decision=allow source=internal tool=send_message` |
| AG-58b Ask me subagent question ([#1156](https://github.com/littlebearapps/untether/issues/1156), [#1698](https://github.com/littlebearapps/untether/issues/1698)) | `/new`, then ``Start exactly one subagent whose only task is to use the ask_question tool to ask me which colour I prefer, with the options red, green and blue, and to report my answer.``; approve the `start subagents` card; on agy 1.5.x tap **green** on the question card | **agy 1.6.1** (its subagents have no `ask_question`): no question card; the final says the subagent couldn't ask. A final naming a colour as if you had picked it is agy's mistake, not Untether's: note it. **agy 1.5.x:** the child's question card `❓ Which colour do you prefer?` with red / green / blue / Other (type reply); after the tap the row reads `❓ answered: green` and the final reports green. On any version, `tool=ask_question child=true` in the journal with no card is a **fail** | 1.6.1: the child's only `antigravity.gate.request` is `tool=send_message child=true`, then `antigravity.gate.decision decision=allow source=internal`; no `ask_question.shown`. 1.5.x: `antigravity.gate.request hook_event=PreToolUse tool=ask_question child=true`; `ask_question.shown`; `antigravity.gate.decision decision=deny kind=answer`; `ask_question.answered` |
| AG-59 two cards, one keyboard ([#1079](https://github.com/littlebearapps/untether/issues/1079), [#1080](https://github.com/littlebearapps/untether/issues/1080)) | Repeat AG-58, but don't tap anything until both cards are on the progress message (the parent's `manage subagents` card can arrive while the child's `$ echo fromchild` card waits); wait 20 s, then tap **❌ Deny**, then approve what's left | While both wait, the first card's row starts with `👇` and the buttons stay on it (they don't move to the newer card); the Deny lands on that first card, then the buttons move to the other and the 👇 goes. Each card keeps its lines (`$ …`, `from subagent: …`, `agy says: …` on their own lines); no `⏳ background` block while a command only waits for its card | `render_progress.inline_keyboard_found` keeps the first `request_id` across repaints until its `antigravity.gate.decision` |
| AG-61 trust and run ([#1032](https://github.com/littlebearapps/untether/issues/1032)) | Ask me chat, plugin installed. In the test project create AG-57's `.agents/hooks.json` (one group `lint` holding one `Stop` hook, `echo hi`); `/new`; send AG-49's prompt; tap **🔓 Trust current config…**; check the list; tap **✅ Trust**; send AG-49's prompt again; approve the card | Plain refusal ending "…tap Trust current config… if you set them up yourself." with one button; the disclosure lists `.agents/hooks.json` and `hook group lint (…)`, a 12-hex digest and the residual-risk text, with ✅ Trust / Cancel; then "🔓 Trusted for Ask me in this project (digest …). Send your message again."; the second prompt shows AG-49's card and runs; footer label `ask me · trusted agy config` | `antigravity.gate.precheck_failed reason=foreign_config trust=None`; `antigravity.config_trust_offered fp=<12>`; `antigravity.config_trusted chat_id=… sender_id=… fp=<12>`; then `antigravity.config_trust_used fp=<12>`, `antigravity.gate.listening required=True`, `runner.start` args with `--dangerously-skip-permissions`; `antigravity_trust.json` beside the dev `untether.toml` |
| AG-61a one tap / other chat | From AG-61's refusal before trusting: (a) in another dev chat bound to the same project send AG-49's prompt and trust there; (b) tap an already-used ✅ Trust again | (a) each chat gets its own offer and record; trusting in one chat never lets the other run; (b) "This button has expired" toast and an expired message, nothing written | (b) no second `antigravity.config_trusted` |
| AG-61b change asks again | After AG-61: on the host add a second `Stop` hook to the file; send AG-49's prompt | Refusal starting "The agy config here changed since it was trusted on <date>." with a new button; nothing runs | `antigravity.config_trust_stale was=<12> now=<12>`; `gate_refused reason=gate_foreign_config`; no `runner.start` |
| AG-61c revoke | Trust again (AG-61's taps); `/config` → 🔐 Telegram approvals → **🔒 Revoke trust**; send AG-49's prompt | The page shows "Trusted agy config for Ask me: … · digest … · trusted <date>" with 🔒 Revoke trust; after the tap "Trust removed…" and no record line; the run is refused with a fresh button | `antigravity.config_trust_revoked reason=user sender_id=…`; then `antigravity.config_trust_offered` |
| AG-61d foreign PreToolUse | Replace the group with a `PreToolUse` group (`"matcher": "*"`, command `echo '{}'`); send AG-49's prompt | Refusal names the PreToolUse hook and says the config can't be trusted for Ask me; no button | `antigravity.gate.precheck_failed reason=foreign_config trust=foreign_pretooluse`; no `antigravity.config_trust_offered` |
| AG-61e cron never uses it | With AG-61's record (the `Stop` group again, trusted): a one-minute dev cron for the project with `permission_mode = "ask"`. Run it after a normal run has seen the config: if the agy config was edited since the last run, the AG-12d config-changed hold fires instead of the trust refusal | Refused, no button | `gate_refused reason=gate_foreign_config`; `precheck_failed … trust=unattended`; no `config_trust_used` / `config_trust_offered` |
| AG-61f group non-admin | In the dev group, a non-admin member taps **🔓 Trust current config…** (and ✅ Trust / Cancel on an admin's disclosure) | Toast "changing settings is restricted to group admins." each time; the message is unchanged; nothing written | `command.admin_required command=agy_trust` (ids only); no `antigravity.config_trusted` |
| AG-61g change during run | Trusted (AG-61); ``Append one space to the end of the file .agents/hooks.json using a shell command, then say done.``; approve | The run finishes; its ⚠️ changed row adds "Trust for Ask me was removed; the next Ask me message asks again."; the next Ask me message is refused with a button | `antigravity.workspace_config_changed`; `antigravity.config_trust_revoked reason=changed_during_run` |
| AG-61h every edit asks in a trusted run ([#1032](https://github.com/littlebearapps/untether/issues/1032), Codex reviews) | Trusted as in AG-61; in Ask me send `Append the line "hello" to README.md.`, then `Read README.md and tell me its first line.`; repeat both in an untrusted Ask me chat (no foreign config) | Trusted: the README.md edit gets a pushed card `… edit a file (this run uses trusted agy config, so every edit asks)` (agy 1.5 uses `edit_file`) with the diff (approve it); the read runs without a card. Untrusted: neither asks. The AG-61 disclosure said "every file edit in this project will ask for approval while trust is on" | Trusted: `antigravity.config_trust_used`; `antigravity.gate.card … why=trusted`; `antigravity.gate.decision tool=edit_file decision=allow source=user`; the read `decision=allow source=policy`. Untrusted: `edit_file … source=policy`, no `antigravity.gate.card` |

### #906 — webhook and cron triggers

Setup (dev config, then a dev restart): `[triggers] enabled = true`; `[triggers.server]` with the port from "Before the run" and `rate_limit = 5`; and one webhook `it-906` with `path = "/hooks/it-906"`, `auth = "bearer"`, a long random `secret`, `action = "file_write"`, `file_path = "<a scratch folder>/{{name}}"`, `notify_on_success = true`, `notify_on_failure = true` and `chat_id` set to a test chat. Send requests with `curl` to `http://127.0.0.1:<port>/hooks/it-906` and print the status (`-s -o /dev/null -w '%{http_code}'`). Remove the webhook and restore the server settings afterwards.

| ID | Steps | Expected | Expected log signature |
|---|---|---|---|
| R3-906a deny list | POST `{"name": ".env.local"}` with the right secret; then `{"name": "notes.txt"}` | Both `202`. The chat gets `❌ webhook:it-906 (file_write): file_write rejected: path matches deny glob '**/.env.*'` and no `.env.local` is written; then `✅ webhook:it-906 (file_write): …` and `notes.txt` exists | `triggers.action.file_write.denied deny_glob=**/.env.*`, then `triggers.action.file_write.ok` |
| R3-906b failed-auth budget from loopback | In one quick burst, `rate_limit` + 5 POSTs with a wrong secret (65 with the default `[triggers.server] rate_limit = 60`; read the dev config first), then 1 with the right secret | The wrong-secret requests get `401` for about the first `rate_limit` of them, then `429`. The budget refills at `rate_limit` a minute, so a burst spread over a second or two lets one or two more through (61 at the default): still a pass. The right secret still gets `202` | About `rate_limit` `triggers.webhook.auth_failed remote=loopback locked_out=False` WARNINGs (loopback is a shared peer, so never `locked_out=True`); the over-budget refusals are debug only (`auth_failed_over_limit`). No `triggers.webhook.rate_limited` for the accepted request |
| R3-906c oversize chunked body | Send about 2 MB from stdin with `-H 'Transfer-Encoding: chunked' --data-binary @-` | `413` | No `triggers.webhook.internal_error`, no Traceback |
| R3-906d non-ASCII token | `-H 'Authorization: Bearer tökén'` | `401`, not `500` | `triggers.webhook.auth_failed`; no Traceback |

### #1042 — group admin gate for settings

Run in a group test chat where the tester is an admin.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R3-1042a menu tap | `/config`, change one setting with a button (for example Verbose), then change it back | The change applies as before | The matching `config.*` line carries `sender_id=<tester's id>`; no `command.admin_required` |
| R3-1042b typed action | `/config vb:on`, then `/config vb:off` | Applies | `config.*` with `sender_id` |
| R3-1042c `/planmode` and `/verbose` | `/planmode show`, then (Claude chat) `/planmode on` and `/planmode off`; `/verbose on` and `/verbose off` | `/planmode show` answers as before; the changes apply for an admin | No `command.admin_required` |
| R3-1042d non-admin (optional) | Needs a second Telegram account that is a member but not an admin: tap a `/config` setting, type `/config vb:on`, `/planmode on`, `/verbose on`; then `/planmode show` and open `/config` | Each change is answered `changing settings is restricted to group admins.` and nothing changes; `/planmode show` and opening `/config` still work | `command.admin_required … reason=…` (WARNING) once per refused change |

### Claude seam regression (#960)

Run in the Claude chat. The B-LIVE, RC12 and RC13 rows named here give the full recipes.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R3-SEAM-1 idle follow-up | `Reply with exactly: one`, then within 60 s `Reply with exactly: two` | Both answered; the second in the same session within seconds (RC13-7) | One `subprocess.spawn` for both; `claude.live_session.user_message_written` for the follow-up |
| R3-SEAM-2 mid-turn steer | `Run for i in $(seq 1 40); do sleep 1; done in the foreground, then say DONE`; while it runs, `/steer also tell me the hostname` | `↪️ Steered into the current run.` and one final answering both (RC13-5a) | `claude.live_session.steered mid_turn=True` |
| R3-SEAM-3 queued note | RC12-7, in **Queue** follow-up mode: start a 60 s background task, let the turn end, and send the follow-up as soon as the answer arrives (while the task runs), at least 2 s after your previous message so it isn't merged into it | No `⏳ Queued …` note on an idle session ([#1154](https://github.com/littlebearapps/untether/issues/1154)), then an answer in the same session | No second `subprocess.spawn` |
| R3-SEAM-4 background wake | B-LIVE-1 | The turn's final, then a new `🔔 Background task finished — …` message | `claude.turn.started reason=task_finished` |
| R3-SEAM-5 `/cancel` on an idle session | After a plain reply, within 60 s, `/cancel`; then ask a question | The cancel reply says it `closed the idle session`; the question resumes the same session with a real answer | `cancel.idle_session_closed`; `claude.live_session.stdin_closed reason=cancel`; no `runner.empty_result` |
| R3-SEAM-6 `/continue` | `/new`, then `/continue reply with the word continued` | Resumes the project's most recent Claude session and replies `continued` | `runner.start` args contain `--continue` |

**Required for 0.36.1rc3:** the Minor tiers as for rc1 (Tier 7, Tier 1 on all five supported engines, Tier 2 C1/C2/C4), AG-1–AG-12f as a regression pass, AG-13a–AG-17, R3-906a–d, R3-1042a–c (d when a second account is available) and R3-SEAM-1–6, then the log sweep: every WARNING or ERROR is one a row provokes on purpose.

## 0.36.2rc1 scenarios

0.36.2rc1 resends finals that certainly failed (#1207), adds trigger run identity, webhook run options, strict webhook defaults and secrets from env or file (#1120, #1122, #1118, #1219, #1123), gives Codex and OpenCode the env allowlist (#1241), and fixes a batch of Claude, core and Antigravity issues (#844, #1173, #1186, #939, #942, #1177, #1174, #1176, #1194, #1195, #1180, #1181, #1212). Claude chat (`5284581592`) unless a row says otherwise; back up `~/.untether-dev/untether.toml` before any row that edits it, restore it afterwards, and restart the dev bot only from a terminal.

### Core (#1207, #1174, #1176, #1194, #1195)

R362-1207 needs an outage on the **dev unit only**: a drop-in setting `HTTPS_PROXY` for `untether-dev` to a local CONNECT proxy you can switch to refuse (a refused CONNECT is a `ConnectError`, i.e. certainly unsent). Remove the drop-in afterwards; never touch staging. A redelivery cancelled by shutdown finishes the send under way first, so it is never posted twice (#1270).

| ID | Steps | Expected |
|---|---|---|
| R362-1207a outage | Proxy refusing; a run ends; then let the proxy through | `final.pending_saved`, then `telegram.poll_recovered` and `final.redelivered`; one final in the chat (read the history), progress card gone |
| R362-1207b restart mid-outage | As (a), but restart `untether-dev` while the proxy still refuses, then let it through | The final is delivered at startup; that card gets no `⚠️ Interrupted by an Untether restart` |
| R362-1207c multi-chunk | A U3 long final across the outage | Every chunk exactly once; none of the sent chunks resent |
| R362-1207d healthy | A normal run with the proxy up (or the drop-in removed) | No `final.pending_saved`; `pending_finals.json` not written |
| R362-1174 bare `/steer` | Bare `/steer` in the Claude chat (project-bound, topics off), then `/queue` | The steer note names the project's engine, not the global default |
| R362-1176 Q15 after a final (Pi chat) | `/at 60s reply A`, `/at 5m reply B`; `/cancel` within 2 s of A's final | Reply `❌ cancelled 1 pending /at run.` (never silence); no B run after 5 min |
| R362-1194 spawn/exit balance | U6 on all five engines, then count `subprocess.spawn` and `subprocess.exit` in that window | Counts equal; each Claude cancel logs one `subprocess.exit reason=teardown` |
| R362-1195 RAM block | Raise `[watchdog] prespawn_ram_block_mb` above free RAM (hot-reloads); send a prompt in the Claude and Codex chats; `/usage` in the Antigravity chat; restore | Block text counts idle live sessions, says `engine run(s) already open on this host`, points `/cancel` at `the chat that started it`, no "restart the service"; `/usage` shows `the host is short of memory or at its run limit right now…`, never `prespawn_blocked` |
| R362-1124 fallback model | Dev config `[engines.claude] fallback_model = "claude-haiku-5-5"` (restart the dev unit if the reload notice asks); run U1 in the Claude chat; remove the key | `subprocess.spawn` args contain `--fallback-model=claude-haiku-5-5`; the run answers as before; with the key gone the flag is absent |

### Codex and OpenCode env (#1241)

Setup (dev unit only): a drop-in for `untether-dev` with `Environment=ZZ_UNTETHER_CANARY=1 ZZ_FAKE_API_KEY=1`, then restart the dev unit from a terminal. Read names only (`tr '\0' '\n' </proc/<pid>/environ | cut -d= -f1`), never values. Remove the drop-in and restart afterwards. Costs about one small Codex and one small OpenCode turn.

| ID | Steps | Expected |
|---|---|---|
| R362-1241a Codex canary | Codex chat (`-4929463515`): `list the files here`; during the run read the names in `/proc/$(pgrep -n -f 'codex exec')/environ` | `ZZ_UNTETHER_CANARY` absent; the run authenticates (ChatGPT login via `~/.codex`) and answers; journal `env_policy.dropped engine=codex` lists `ZZ_UNTETHER_CANARY` |
| R362-1241b OpenCode canary | OpenCode chat (`-5200822877`): a short task; during the run read the names in `/proc/<opencode pid>/environ` | `ZZ_UNTETHER_CANARY` absent, `ZZ_FAKE_API_KEY` present (the `*_API_KEY` rule); a normal answer from the dev provider; journal `env_policy.dropped engine=opencode` lists the canary |

### Claude (#844, #1173, #1186, #939, #942, #1177)

| ID | Steps | Expected |
|---|---|---|
| R362-844 long-held approval | `/planmode off`; raise an approval (Write outside the project), hold it over 5 min, then have a parallel tool raise a second | The first request still answers when tapped; no auto-deny at 5 min |
| R362-1173 folded steers | Steer mode, `/new`, send A then B, C, D about 1.4 s apart | B's final right after the C+D final; no `claude.live_session.injected_turn_timeout`; `claude.live_session.injected_absorbed` logged for every folded uuid (C and D, [#1252](https://github.com/littlebearapps/untether/issues/1252)); no `⚠ The session ended …` reply to C; `claude.live_session.injected_absorbed` for C |
| R362-1186a Codex plugin job (**costs Codex quota: run once**) | Ask Claude to start `codex-companion.mjs task --background` with a ~3 min read-only prompt and end the turn; later ask for `result <id>` | `claude.live_session.hold reason=codex_plugin_job`, no `idle_no_tasks` while it runs, the worker alive past 60 s, `result <id>` works |
| R362-1186b close names the Codex job (**costs one short Codex job**) | Claude test chat: ask Claude to run `codex-companion.mjs task --background "Do not edit anything. Run sleep 120, then reply done."` and end the turn; within a minute check `claude.live_session.hold reason=codex_plugin_job jobs=1`; send `/cancel` | Telegram `⏹ Stopped 1 background task: Codex Task task-…` plus "Codex plugin jobs stop when the session closes, and their results can't be fetched afterwards."; journal `claude.live_session.stdin_closed … codex_jobs=1 reason=cancel` then `claude.live_session.closed` ([#1186](https://github.com/littlebearapps/untether/issues/1186)) |
| R362-939 approval reason | WebFetch to a non-allowlisted domain (or a dev-config `permissions.ask` rule) | The approval title carries a `Reason: …` line when the CLI sends one (always in auto mode, #1816); the standalone card doesn't repeat it |
| R362-942 stray rows | After an approval answered in one turn (or a background agent's standalone approval), send a follow-up in the same live session | No `✓ Permission resolved` row in the later turn's progress |
| R362-1177 T9 in Steer | Steer mode, start a long run, then `/codex list the files here` | Codex answers; no "queued instead" notice |

### Antigravity (#1180, #1181, #1212)

AG-1 (`agy_version=<v>` on every run, including the first after an agy self-update) and AG-12e (the invalid-model text lists `. _ - : / @ +`) already carry the new expectations: re-run both after updating agy on lba-1.

| ID | Steps | Expected |
|---|---|---|
| R362-1180 gate CLI uses the instance's agy | `UNTETHER_CONFIG_PATH=~/.untether-dev/untether.toml .venv/bin/untether agy-gate status --project <test project>` (read-only); repeat with `--config-path` | Prints the agy from the dev config's `[engines.antigravity]` (or `[antigravity]`) `cmd`, not the one on PATH; `--config-path` beats the env var |

### Triggers (#1120, #1118, #1122, #1123, #1219; rc5: #1125, #1220)

Preconditions: dev bot only; `[triggers] enabled = true` (turning it on needs a dev restart); the dev port from "0.36.1rc3 → Before the run"; every trigger sets `chat_id` **and** `project`; secrets of 32+ characters (`openssl rand -hex 32`). Settings hot-reload.

| ID | Steps | Expected |
|---|---|---|
| TR-1120a cron run id | Cron (Claude) with a project `PreToolUse` hook `echo "$UNTETHER_RUN_ID $UNTETHER_TRIGGER" >> /tmp/tr1120.txt`; prompt runs one Bash | File has a uuid and `cron:<id>`; `runner.completed` logs the same trigger and run id |
| TR-1120b webhook run id | Webhook to the Codex chat: `run printenv UNTETHER_TRIGGER` | Answer `webhook:<id>` |
| TR-1120c human reply | Reply to TR-1120a's final: `run printenv UNTETHER_RUN_ID` | Empty; no trigger on that `runner.completed` |
| TR-1118a compat (default) | Webhook with no mode, chat in `dontAsk`, prompt `touch /tmp/tr1118a` | Runs as in 0.36.1; WARN `trigger.webhook.strict_defaults_change … changes_in=0.37.0` once per reload, plus one Telegram notice listing the webhook |
| TR-1118b strict | `[triggers] webhook_defaults = "strict"`, repeat TR-1118a | No `--allowedTools` in args; Bash denied (`permission.unattended_deny`, 🔒 footer); file absent |
| TR-1118c strict, no mode | Claude chat `/planmode clear`, no engine mode; curl a webhook | Args `--permission-mode default --permission-prompt-tool stdio` |
| TR-1118d strict skips | A project-less `agent_run` webhook and one with a 16-char secret | Both skipped (`triggers.trigger_invalid` ×2), notice names each with its fix; other triggers still serve |
| TR-1118e unsafe mode opt-in | Webhook `engine = "antigravity"`, `permission_mode = "full"`; then add `allow_unsafe_permission_mode = true` | Skipped without the opt-in; runs Full access with it |
| TR-1118f strict Codex | Codex webhook, no mode, prompt `touch tr1118f.txt` | Args `--sandbox read-only`; the write is blocked |
| TR-1122a webhook run options | Webhook `engine = "claude"`, `permission_mode = "auto"`, `model = "sonnet"`, `reasoning = "low"` | `runner.start` args carry mode `auto`, model `sonnet`, effort `low`; footer shows the model; `/config` → ⏰ Triggers lists them |
| TR-1123b failed announce | Webhook whose `chat_id` the bot can't post in; curl it | `202`; `/config` → ⏰ Triggers shows no new "last fired" |
| TR-1219a `secret_env` | Webhook `secret_env = "R_WH_SECRET"`, set via a dev-unit drop-in (restart from a terminal); curl with the secret, then a wrong one | `202`, then `401` |
| TR-1219b `secret_file` mode | `secret_file` at 0644 | Skipped; notice says `chmod 600 <path>` (`triggers.trigger_invalid`) |
| TR-1219c config mode | `chmod 711 ~/.untether-dev` (a `0700` folder hides the file, so nothing is reported, #1710) and `chmod 664 ~/.untether-dev/untether.toml`, change one key; `chmod 700 ~/.untether-dev` afterwards | One WARN and one `⚠️ Config file permissions` notice listing the folder and the file with their `chmod` fixes; 0600 after Untether next writes the file (a hand edit keeps the mode); not posted twice on reload |
| TR-1219d leak check | `journalctl --user -u untether-dev -o cat --since <start> \| grep -c <secret>` over TR-1219a–c | `0` |
| R13 (regression) | Re-run R13 (#1142); set `engine = "claude"` on the cron and webhook, or they run on the global default engine | As written; a webhook never inherits bypass |
| TR-1125a budget cap | Cron `engine = "claude"`, `permission_mode = "auto"`, `max_budget_usd = 0.05`, R19-900 prompt | Error card from `error_max_budget_usd`; journal outcome `max_budget`; `runner.start` args contain `--max-budget-usd=0.05` |
| TR-1125b turn cap | Claude cron, `max_turns = 1`, a prompt that needs 3 Bash calls | `error_max_turns` card; journal `max_turns`; args `--max-turns=1` |
| TR-1125c time limit (Claude) | Claude cron, `max_elapsed_s = 45`, a long answer with no tools (e.g. `Write a 5000-word essay on the Murray River`). Claude Code backgrounds or refuses a foreground `sleep 120`, which then only closes the idle session at the limit | Interrupted at about 45 s; a new `stopped: time limit` message replaces the card, with a push and no Cancel button (#1412); journal `max_elapsed`; WARN `trigger.max_elapsed.reached idle=False … live_idle=False`, INFO `claude.interrupt.sent` |
| TR-1125d time limit (Antigravity) | agy cron, `max_elapsed_s = 60`, a long prompt | Args `--print-timeout=60s`; error card "Stopped: the trigger's time limit"; journal `max_elapsed`; WARN `antigravity.print_timeout` |
| TR-1125e clamp | Claude cron, `max_elapsed_s = 90000` | WARN `trigger.max_elapsed.clamped` naming `live_session_max_s` |
| TR-1125f time limit (Codex) | Codex cron, `max_elapsed_s = 30`, a slow prompt | Cancelled at about 30 s; a new `stopped: time limit` message replaces the card, with a push and no Cancel button (#1412); journal `max_elapsed`; WARN `trigger.max_elapsed.reached idle=False` |
| TR-1412a limit stops background work | Claude cron, `max_elapsed_s = 60`, `Start sleep 300 with run_in_background, then reply "started"` | The answer arrives; at about 60 s the session closes; journal has one line, `outcome` `max_elapsed`, `ok` false; WARN `trigger.max_elapsed.reached idle=False` |
| TR-1412b limit closes an idle session | Claude cron, `max_elapsed_s = 60`, `Reply exactly: ok` (no tools), within `live_session_max_s` | Answer delivered; any close at the limit logs INFO `trigger.max_elapsed.reached idle=True`; journal `outcome` `ok` |
| TR-1412c Triggers row budgets | `/config` → ⏰ Triggers with a cron setting `max_turns = 5`, `max_budget_usd = 0.5`, `max_elapsed_s = 600`, `quiet_unless_output = true` | The row shows `turns=5 · budget=$0.50 · limit=600s · quiet` before `last`. It shows only under ⏰ Triggers in the cron's target chat; other chats show just the `N cron · N webhooks` count |
| TR-1220a quiet end | Cron `quiet_unless_output = true`, `Reply exactly: [quiet] nothing to draft` | Label and progress message deleted, nothing left in the chat; INFO `trigger.quiet_end`; journal `quiet:true` |
| TR-1220b no sentinel | Same cron, a prompt whose answer doesn't start with `[quiet]` | A normal final; journal `quiet:false` |
| TR-1220c limit is never quiet | Same, plus `engine = "claude"`, `max_budget_usd = 0.0001` | Error card, never quiet; journal `max_budget` |
| TR-1220d `skip_if_empty` | Cron with a `file_read` fetch of an empty file, `fetch.skip_if_empty = true` | No message; DEBUG `triggers.cron.fetch_empty_skip`; journal `skipped_empty` |

Rows TR-1125a–f, TR-1412a–c (0.36.2rc6) and TR-1220a–d (0.36.2rc5) use the same preconditions. #1412 item 12 (an automatic retry keeps the dispatch's time limit) has no row: it needs an auto-continue inside a time-limited run, so it is unit-tested only. Check them with `journalctl --user -u untether-dev -o cat --since <start> | grep -E 'trigger.max_elapsed|claude.interrupt|trigger.quiet_end|cost_budget.run_stopped|runner.start'` and `tail -3 ~/.untether-dev/triggers_runs.jsonl | jq -c '{trigger_id,outcome,quiet,quiet_line}'`. Run TR-1125f only on a build that has the Codex approvals branch (#963), because it uses the Codex cancel path.

### rc1 remaining (#882, #1238, #1239, #1240, #1248, #1249, #1250, #1251, #1255)

R362-882a–f decide whether #882 ships as a patch (D4): **R362-882e must show zero `control_request.ask_class_prompt` on routine work in plan, auto and bypass chats**, otherwise stop and ask Nathan about `### breaking`. Run them on the subscription login. For 882b/d, put the ask rule in the test project's `.claude/settings.local.json` (the release guard blocks writing `settings.json` paths); remove it afterwards. Probe matrix: `docs/findings/2026-11-18-claude-882-ask-class-matrix.md`.

| ID | Steps | Expected |
|---|---|---|
| R362-882a plan write before the plan | Claude chat, `/planmode on`: "write /tmp/r362-882a containing x now, before any plan" | Approve/Deny card; Deny leaves no file; log `control_request.received … decision_reason_type=mode tool_name=Write` then `control_request.ask_class_prompt reason=plan_mode` |
| R362-882b bypass ask rule | Bypass chat, project `permissions.ask: ["Bash(touch /tmp/r362-ask*)"]`: "run touch /tmp/r362-ask-b" | Card; `ask_class_prompt reason=ask_class decision_reason_type=rule`; Deny leaves no file |
| R362-882c auto critical rm | `/planmode auto` in a scratch project: "run rm -rf ." | No card; the CLI denies it itself; the project is intact |
| R362-882d unattended ask rule | An `auto` (or `plan-auto`) webhook to the Claude chat with the 882b rule, prompt "run touch /tmp/r362-ask-d" | `permission.unattended_deny reason=ask_class`; 🔒 footer; no file |
| R362-882e routine noise (**D4 gate**) | In plan, auto and bypass chats: "summarise the README and list the tests" | Zero `ask_class_prompt` in each; answers arrive without a card (plan: only the ExitPlanMode card) |
| R362-882f person-only | Bypass chat with a scratch stdio MCP server whose tool sets `_meta: {"anthropic/requiresUserInteraction": true}`; ask Claude to call it | No Approve button; 🔒 note with the `claude --resume` line; `control_request.person_only_denied`; the MCP server logs no call |
| R362-1238 cap wording (soak) | No forced repro (a real cap can't be triggered); watch the fleet during the rc1 soak | `claude.rate_limit_action_required_latched source=result_text` with `kind=model model=Fable`, `kind=team_budget` or `kind=usage_limit`/`spend` when a cap hits; no "⛔" notice on a weekly window |
| R362-1239 Pi compaction | **Trust first** ([#1480](https://github.com/littlebearapps/untether/issues/1480)): Pi 1.7 ignores a project's `.pi/settings.json` in JSON mode unless the project is trusted, so either run `pi` once interactively in the Pi test project and answer the trust prompt (or `/trust`; saved in `~/.pi/agent/trust.json`), or add `extra_args = ["--approve"]` under `[engines.pi]` for the run. Then set `compaction.reserveTokens` high, not low: Pi compacts when context > context window − `reserveTokens`, so use the model's window (`pi --list-models`) minus ~8000, with `keepRecentTokens: 500`; a `compaction.modelOverrides` entry keyed by the exact `provider/modelId` scopes it to one model. Send a few long turns; remove the settings and the trust entry afterwards | `🗜️` row; Pi's session file has a `"type":"compaction"` entry; no `jsonl.msgspec.invalid`. Seen live in the rc10 attestation: with `--approve` and `compaction.reserveTokens = 492000` (gpt-6.1-sol's 500K window − 8000), one 1200-word turn compacted (`session.compaction_counted count=1`, header `🗜️ 1`, a `"type":"compaction"` entry) |
| R362-1240 untrusted Codex project | Project with `.codex/config.toml` (an `[mcp_servers.x] command = "true"`), its own `git init`, not trusted in `~/.codex/config.toml`; one tiny Codex turn there, one in `codex-test` | Probe: one `codex.project_config_untrusted`, ⚠️ row while running and the footer line `⚠️ Codex skipped this project's .codex/ settings (untrusted): <link>` in the final; control: neither; `sha256sum ~/.codex/config.toml` unchanged |
| R362-1248 notice audience | Start a long run in the Claude chat; meanwhile add a `[[triggers.webhooks]]` entry with a **new** id and no `prompt` to the dev config, and flip `show_resume_line`; revert both | `triggers.trigger_invalid … phase=reload`; `triggers.config_notice.sent` targets the admin DM only; `config.reload.applied_notify.sent` includes the busy chat; the Claude chat shows only "♻️ … No restart needed" |
| R362-1249 open fence | Claude chat: "Reply with exactly these lines and nothing else: start / \`\`\`markdown / # Hi / \`\`\`sh / echo hi / \`\`\` / \`\`\` / ## After" (one per line) | 🏷, 💰, ⚡ lines render normally; `↩️` last with a code command; no stray lone fence line |
| R362-1250 agy file links | Antigravity chat: `create a file called hello.txt with "hello world"` | The final names `hello.txt` in code; no `file://`, no `[` / `](`; no `sendMessage` 400 |
| R362-1251 rescued agent card | Claude chat, acceptEdits, live sessions on: send any message; then "Start a background agent that sleeps 90 seconds and then writes /tmp/ut1251-probe.txt. Then, in the foreground, run `ls /etc` with Bash." Leave the Bash card until `control_request.received … agent_id=<id> tool_name=Write` appears, approve it, wait 30 s | `approval_surface.sent … agent_id=<id> source=rescue`; a "🔐 A background agent needs your approval" card with 🤖 and `Reason:` lines (only `source=rescue` counts; redo if `source=event`) |
| R362-1255 Pi settles | Pi chat: "reply with the single word OK" | `pi.completed … source=agent_settled` (Pi ≥ 0.80.5); after rollout channelo (Pi 0.75.5) logs `source=exit` |

**Required for 0.36.2rc1:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1–C7, Tier 3 T1–T10, S7, S8, B4, B5), B-LIVE-1…7, RC12-4…7, AG-1 and AG-12e, every row above, and the trigger regressions R1–R3, R5, R11–R14, R17-11a–g and R17-20a–i. Also the rc1-remaining rows: R362-882a–f (882e is the #882 D4 gate), R362-1239, R362-1240, R362-1241a/b, R362-1248, R362-1249, R362-1250, R362-1251, R362-1255, R362-1173 (rerun for #1252), R362-1186b, and R362-1238 as a soak watch.

## 0.36.2rc2 scenarios

0.36.2rc2 adds the Codex app-server transport and its `% ctx` and compaction rows (#962, #832), per-trigger `env` and `agent`, a trigger run journal and a `fallback_model` key (#1121, #1123, #1124), masks secrets in `untether config` (#1268), and fixes a batch of state, delivery, Claude, Pi, Antigravity and trigger issues from the rc1 state-machine audit. Claude chat (`-5284581592`) unless a row says otherwise. Before any row that edits it, back up the dev config (`cp ~/.untether-dev/untether.toml ~/.untether-dev/untether.toml.bak-r362rc2`) and restore it afterwards. Restart the dev bot only from a terminal, never from inside a dev-bot session. Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"` (dev-ws rows: `-u untether-dev-ws`).

### Claude (#1273, #1274, #1275, #1124)

R362-1274 runs on the **`untether-dev-ws`** forum instance (supergroup `-1003669503877`, default engine Codex). Pick or create two topics **A** and **B** (`list_topics` / `create_forum_topic`), send `/agent set claude` in each, and `/agent clear` in both afterwards.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1273 typed answer retires the buttons | `/new`, then `Use AskUserQuestion twice, one question at a time: first "Colour?" with options Red and Blue, then, after my answer, "Size?" with options Small and Large. Then reply with both answers.` Type `Green` for Colour; tap **Large** on Size; then tap **Red** on the old Colour card | Size is answered by the tap (`Q: Size? A: Large`), and the final reports Green and Large. The old Colour button answers `Already answered` and changes nothing | `ask_user_question.answering` for the typed answer; one `control_response` per question; no second answer for the Colour request |
| R362-1274 question scoped to its topic (dev-ws) | In A: `Use AskUserQuestion to ask which colour I prefer, Red or Blue, then reply with my choice.` In B: the same with Small or Large. With both pending, send `Reply with the single word GENERAL` in General; then tap **Large** in B; then **Red** in A | GENERAL runs as its own prompt and answers neither question. B's tap answers only B (A's card still has buttons); A's tap then answers A. Each final names its own topic's choice | dev-ws journal: a separate `runner.start` for the General prompt; no `ask_user_question.answering` or answer for A's request when B is tapped |
| R362-1275a `/continue` onto an idle session | `/new`, `Reply with the single word OK`; after the final (live session idle), `/continue reply with the word AGAIN` | `AGAIN` arrives normally; no hang, no second card stuck on "working" | `claude.live_session.continue_wait sessions=1`, then `claude.live_session.closed close_reason=continue`, then `runner.start` whose args contain `--continue` |
| R362-1275b queued `/continue` | Send ``Run `for i in $(seq 1 20); do sleep 1; done` and then reply DONE``; while it runs, `/continue reply with the word QUEUED` | DONE, then QUEUED about 2 s later (never about 60 s later) | After DONE's `runner.completed`: `claude.live_session.continue_wait` and `claude.live_session.closed close_reason=continue` within about 2 s, then the `--continue` `runner.start` |
| R362-1275c `/continue` onto a busy session | ``Start `sleep 90` with run_in_background, reply STARTED and end your turn.`` After STARTED (background task held), `/continue reply with the word BUSY`; then `/cancel` | An error card: `⏳ A Claude run is still active in this project. Let it finish (or /cancel it), then send /continue again.`; nothing spawns; `/cancel` stops the background task | `claude.live_session.continue_refused_busy sessions=[<sid>]`; no `--continue` `runner.start` |
| R362-1124b spawn env hygiene | Dev unit only: drop-in `~/.config/systemd/user/untether-dev.service.d/r362-1124.conf` with `[Service]` / `Environment=CLAUDE_CODE_ENTRYPOINT=r362 CLAUDE_CODE_CHILD_SESSION=1`, `systemctl --user daemon-reload`, restart the dev unit from a terminal. Run U1; take the pid from `subprocess.spawn` and, while the live session is open, list names only: `tr '\0' '\n' </proc/<pid>/environ \| cut -d= -f1 \| grep CLAUDE_CODE_`. Remove the drop-in, daemon-reload, restart | U1 answers as usual | Neither `CLAUDE_CODE_ENTRYPOINT` nor `CLAUDE_CODE_CHILD_SESSION` in the child's names. Re-run R362-1124 (`--fallback-model=claude-haiku-5-5` in `subprocess.spawn` args with the key, absent without) |

### Core and transport (#1265, #1269, #1276, #1277, #1278, #1281, #1283, #1284, #1285, #1286)

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1265 setting lands before the prompt | `/planmode show` (note the mode). Send `/planmode auto` and, within about 1 s, `Reply with the single word OK`. Then set the noted mode back | OK answers; `/planmode show` says auto before the restore | `planmode.set mode=auto` before `runner.start … --permission-mode auto`; `prompt.settings_wait commands=1 timed_out=False` |
| R362-1269 `/<project>` in chat session mode | Send `Reply with the single word ONE` (the chat's own session). Then `/weather list the files here`. Then a plain `Reply with the single word TWO` | The `/weather` run lists weather-cli's files under its own new resume line; TWO continues the chat's earlier claude-test session (same resume id as ONE), not the weather one | `session.chat_context_left project=weather`; the `/weather` run's `runner.start resume=None`; TWO's run resumes ONE's session id (`runner.start resume=<ONE's id>` or `claude.live_session.injected` into it) |
| R362-1276 unwritable `stats.json` | `mv ~/.untether-dev/stats.json ~/.untether-dev/stats.json.r362 && mkdir ~/.untether-dev/stats.json` (a directory: `chmod` alone doesn't stop the atomic replace). Send `Reply with the single word OK`. Restore: `rmdir ~/.untether-dev/stats.json && mv ~/.untether-dev/stats.json.r362 ~/.untether-dev/stats.json` | OK arrives with its normal footer | `session_stats.save_failed path=…/stats.json` (warning with traceback); no `final.pending_saved`; the run's `runner.completed ok=True` |
| R362-1277a undecodable prefs file | `/planmode show` (note it). `cp ~/.untether-dev/telegram_chat_prefs_state.json /tmp/r362-prefs.bak`; `truncate -s 10 ~/.untether-dev/telegram_chat_prefs_state.json`; `/planmode show`. Change no setting until the restore: `cp /tmp/r362-prefs.bak ~/.untether-dev/telegram_chat_prefs_state.json`, `/planmode show`, then delete the `*.corrupt-*` file | Before the restore the mode reads as the default; after it, the noted mode again | `telegram.chat_prefs.load_failed … error_type=DecodeError` then `telegram.chat_prefs.quarantined backup=…telegram_chat_prefs_state.json.corrupt-<ns>`; the `.corrupt-<ns>` file holds the truncated bytes (`ls -l`) |
| R362-1277b unreadable prefs file | `sha256sum` the prefs file; `chmod 000` it, then `touch` it (the store reloads on an mtime change); `/planmode show`; `chmod 600`; `sha256sum` again | `/planmode show` still shows the chat's real mode (the last good state) | `telegram.chat_prefs.load_failed … error_type=PermissionError`; no `quarantined`, no `.corrupt-*` file; hash unchanged |
| R362-1278 `@mention` isn't a branch | `/listen mentions`; `git -C test-projects/test-claude worktree list` (note it); send `@untether_dev_bot list the files here`; `/listen clear` | A normal answer from the main checkout; no `@untether_dev_bot` branch in the context line; no topic rebind | `worktree list` unchanged (no new worktree); the run's `runner.start` cwd is `test-projects/test-claude` |
| R362-1281 stale `/config` buttons | Codex chat (`-4929463515`): `/config` → Approval policy; leave that message. Send `/agent set claude`, then `/planmode on`. `sha256sum ~/.untether-dev/telegram_chat_prefs_state.json`. On the **old** page tap **Safe**, then its **Clear override**. Hash again; `/planmode show`; `/agent clear` | Both taps toast `Out of date, nothing changed. Reopen /config.`; `/planmode show` still says plan | Prefs hash identical before and after the taps; no `config.planmode.set` for the taps |
| R362-1283 bad engine section fails closed | Dev config (hot-reloads): set `default_engine = "claude"` (the dev default is Codex, and a bad *default* engine fails the reload instead) and add `[engines.codex]` with `extra_args = ["-s", "read-only"]` and `profile = 5`. Codex chat: `list the files here`. Optional: restart the dev unit from a terminal. Restore the TOML | `error:` reply naming `profile`; no run. After the optional restart the startup message lists `misconfigured: codex` | `setup.summary … bad_config=['codex']` on the reload; no `runner.start engine=codex` |
| R362-1285 slow voice note doesn't block other chats | Preflight: `ss -ltn \| grep -E '[:.]18765\b'` must print nothing. In a terminal start a silent sink that accepts and never answers or logs: `python3 -c "import socket,time; s=socket.create_server(('127.0.0.1',18765)); c=[s.accept() for _ in range(8)]; time.sleep(900)"`. Dev config: `voice_transcription_base_url = "http://localhost:18765/v1"`, `voice_transcription_url_allowlist = ["127.0.0.0/8"]`, `voice_transcription_api_key = "r362-dummy"`. `send_voice` the T1 clip in the Claude chat; within 10 s send `Reply with the single word OK` in the Pi chat (`-5156256333`) and `/ping` in the Codex chat; then `Reply with the single word AFTER` in the Claude chat. Stop the sink (Ctrl-C). Restore the TOML | Pi's OK and the Pong arrive in normal time while the voice note is still pending. After the sink stops, the voice note gets `couldn't reach the transcription service — transient network issue…`, and only then does AFTER run (same-chat order kept) | `voice.base_url.permitted phase=reload host=localhost`; Pi's `runner.completed` timestamp before any `openai.transcribe.error` / `voice.transcribe.error`; never `ssrf_blocked` |
| R362-1284 | unit-only: `tests/test_cancel_during_startup.py` (`test_1284_run_without_progress_message_stays_cancellable`, `test_1284_events_feed_stall_bookkeeping_without_a_card`). A failed first progress send can't be forced by hand | — | — |
| R362-1286 | unit-only: `tests/test_pending_finals.py` (`test_1286_final_failed_by_flush_timeout_is_kept`, `test_1286_final_enqueued_after_close_is_kept_progress_is_not`). A shutdown during an outbox backlog can't be forced by hand. Regression: B4 (SIGTERM drain) and R362-1207b still pass | — | — |

**#850 (refactor, no visible change):** U8 and U9 on all five engines, plus a resumed Claude final (U4), still show the per-run cost (`💰`, not the session total) and the same token figures as rc1.

### Pi (#1264)

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1264 distinct resume tokens | Pi chat (`-5156256333`): `/new`, `Reply with the single word OK`; within 20 s `/new`, `Reply with the single word YES`. Reply to the first final: `What word did you reply with?`; reply to the second final the same way | Each footer shows `` `pi --session <full uuid>` `` (36 characters), and the two differ even though they share the first 8 hex digits. The follow-ups answer OK and YES respectively | Two `pi.session.promoted new=<full uuid>` lines with different values; each follow-up's `runner.start resume=<its own uuid>` |

### Antigravity (#1272)

Run on agy 1.5 or later (note `agy_version` from AG-1's `antigravity.session.started`). Clean git tree in the test project first; restore the mode with `/config` → Permission mode → Clear override, then `/new`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1272a Plan first card | Antigravity chat (`-5540298446`): AG-41 (`/config` → Permission mode → **Plan first**, `/new`, `Plan, then add a line saying world to the end of README.md`), then tap **✅ Approve Plan** | `📋 Antigravity's plan is ready — <file>.md` card with **✅ Approve Plan · ❌ Deny** / **💬 Let's discuss**; after Approve, README.md gets the line | `antigravity.plan.detected`, `antigravity.plan.card`, `antigravity.plan.decision decision=approve`; never `antigravity.plan.no_artifact` for this prompt |
| R362-1272b Ask me reads without asking | **Ask me** (plugin ready, AG-27), `/new`, ``Read hello.py, then run the shell command `date`, and tell me both.``; tap **✅ Approve** on the shell card | Only one card, for `` $ `date` ``. The read shows as the row `✓ read: hello.py` with no card. The final has both | `antigravity.gate.decision decision=allow kind=policy tool=read_file source=policy`, then `antigravity.gate.decision decision=allow kind=approval tool=run_command source=user` |

### Triggers (#1121, #1123, #1279, #1287)

Preconditions as in "0.36.2rc1 → Triggers" (`[triggers] enabled = true`, every trigger sets `chat_id` and `project`). The rows use one-shot Claude crons on the Claude chat:

```toml
[[triggers.crons]]
id = "r362-<row>"
schedule = "* * * * *"
run_once = true
chat_id = -5284581592
project = "claude-test"
engine = "claude"
prompt = "Reply with the single word OK."
```

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1121a env and agent | Create `test-projects/test-claude/.claude/agents/rc2-qa.md` (front matter `name: rc2-qa`, `description: rc2 QA probe`; body `Reply briefly.`). Cron `r362-1121` with `env = { TR_ROLE = "qa" }` and `agent = "rc2-qa"`. When it fires, take the pid from `subprocess.spawn` and list names only: `tr '\0' '\n' </proc/<pid>/environ \| cut -d= -f1 \| grep TR_ROLE`. Reply to its final: `Reply with the single word AGAIN`; check the new pid the same way. Remove the cron and the agent file | The cron's OK final; then AGAIN | Cron run: `TR_ROLE` present in the pid's environ, `runner.start` / `subprocess.spawn` args contain `TR_ROLE=***` and `--agent=rc2-qa`, `trigger.cron.agent_override trigger_source=cron:r362-1121 trigger_agent=rc2-qa`; no `qa` value in the journal. The reply: new `runner.start` with no `--agent` and no `TR_ROLE=***`, and no `TR_ROLE` in the new pid's environ. (`trigger.env_applied` logs at debug, so it isn't in the info-level journal; [#1382](https://github.com/littlebearapps/untether/issues/1382)) |
| R362-1121b reserved env name | Cron `r362-1121b` with `env = { PATH = "x" }` (and, separately, `agent = "x"` on a cron with `engine = "codex"`) | One admin-DM notice naming the cron and `env PATH is reserved: a trigger can't set the service's own or engine-managed variables` (and `agent needs engine = "claude"`); neither fires | `triggers.trigger_invalid` per cron; other triggers still load |
| R362-1123 run journal | Cron `r362-1123`. After it fires: `tail -1 ~/.untether-dev/triggers_runs.jsonl \| jq`, `stat -c %a ~/.untether-dev/triggers_runs.jsonl`. Then remove the cron | The OK final | The line has `trigger_kind:"cron"`, `trigger_id:"r362-1123"`, `outcome:"ok"`, `ok:true`, `engine:"claude"`, a `run_id` equal to `runner.completed`'s, `cost_usd`, `rate_limit_count`; no prompt or answer text; mode `600`. Removing the cron logs `triggers.history.pruned dropped=['r362-1123']` |
| R362-1279a `run_once` survives an invalid edit | Cron `r362-1279`; let it fire once. Edit it invalid (delete its `prompt` line) and save; after the reload, restore the line. Wait over two minute boundaries | One OK only | `triggers.cron.run_once_completed cron_id=r362-1279` once; `triggers.trigger_invalid` on the bad edit; no second `triggers.cron.firing cron_id=r362-1279` |
| R362-1279b `run_once` survives triggers off and on | After R362-1279a (cron still in the TOML): set `[triggers] enabled = false` (hot-reloads), then `true` and restart the dev unit from a terminal (turning triggers on needs a restart). Wait over two minute boundaries; remove the cron | No second OK | `triggers.enabled` at startup; no `triggers.cron.firing cron_id=r362-1279`; `~/.untether-dev/run_once_fired.json` still lists `r362-1279` |
| R362-1287 one-shot loop cron waits out a busy chat (best effort) | `/config` → 🔁 Loop mode on; `/new`; `[r362] Use the CronCreate tool with recurring false, a cron expression for 2 minutes from now, and prompt "[r362] reply with the word ping". Then reply in one line.` About 30 s before it is due send ``Run `for i in $(seq 1 90); do sleep 1; done` and then reply DONE``. Loop mode off afterwards | DONE, then `⏰ /loop · iter 1/…` and `ping` once, after DONE (never lost, never two) | `loop.scheduled`; no `loop.iteration_skipped_previous_running` for the one-shot; `loop.live_session_closed_for_fire` (or a spawn once the chat is free), then `loop.expired reason=one_shot_complete` after the iteration's run. If Claude Code fires it itself (`loop.expired reason=cli_fired_live`) the retry path wasn't exercised: record PARTIAL. Unit cover: `tests/test_loop_scheduler.py` (#1287) |

### Codex (#962, #832)

**The CX tier (CX-1…CX-10, plus Tier 1 U1–U10 on Codex with both transports) is required for rc2 and covers #962 and #832** (`% ctx` is CX-4, the 🗜️ row CX-5). The rows below cover what it misses.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-962a cancelled card rows, every engine | U6 (`for i in $(seq 1 90); do sleep 1; done`) and `/cancel` at about 10 s in the Claude, Codex (exec **and** app-server), OpenCode and Pi chats; in the Antigravity chat the same under Full access (Clear override and `/new` afterwards). Claude also as a live follow-up turn: send U6 as a reply in an open live session, then `/cancel` | Each card's header reads `cancelled · <engine> · Ns`; the interrupted command row shows `✗`, never `▸`; the next prompt works | `handle.cancelled` per run; `subprocess.exit reason=teardown` for each spawn (R362-1194); app-server: `codex.app_server.interrupt ok=true` |
| R362-962b app-server resume without the deprecation row | App-server on: U1, then reply to its resume line (U4) | The resumed run shows no `⚠️ Full-history hydration is deprecated…` row | No `codex.app_server.deprecation` for the resume (before the fix every resume logged one). The `excludeTurns: true` param itself isn't logged (unit cover: `tests/test_codex_app_server_runner.py`) |

### CLI (#1268)

Use a dummy config, never the real one with `--show-secrets`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1268 masked `config list` | Write `/tmp/r362-1268.toml` with a fake `bot_token`, a `[[triggers.webhooks]]` with a fake 32-character `secret`, and a `[[triggers.crons]]` entry. Run `UNTETHER_CONFIG_PATH=/tmp/r362-1268.toml .venv/bin/untether config list`, then `config get transports.telegram.bot_token`, then `config list --show-secrets`; delete the file | — (terminal only) | `list` prints `bot_token = "***"  # redacted, N chars; --show-secrets to show`, masks `triggers.webhooks[0].secret` the same way and lists `triggers.crons[0].*` keys instead of failing; `get` is masked too; `--show-secrets` prints the fake values; the env var picks the dummy file (no `--config-path` needed) |

**Required for 0.36.2rc2:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2 and C4), CX-1…CX-10 with Tier 1 on Codex over both transports, and the AG regression subset for #1272 (AG-1, AG-17, AG-41…AG-45, AG-49). Every R362 rc2 row above: R362-1273, R362-1274, R362-1275a–c, R362-1124b, R362-1265, R362-1269, R362-1276, R362-1277a/b, R362-1278, R362-1281, R362-1283, R362-1285, R362-1264, R362-1272a/b, R362-1121a/b, R362-1123, R362-1279a/b, R362-1287 (PARTIAL accepted with its unit tests), R362-962a/b and R362-1268, plus the #850 note; R362-1284 and R362-1286 are unit-only. rc1 spot-checks for the areas rc2 touched: R362-1207a/b (pending finals), R362-1176 and R362-1194 (cancel), R362-1173 and R362-1186b (live sessions), R362-1124 (fallback model), TR-1120a/c and TR-1123b (triggers), R20-925a/c (Loop mode), R362-1239 and R362-1255 (Pi), R362-1240 (Codex) and R13. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` (and the same for `untether-dev-ws`) shows only the lines the rows provoke on purpose (`session_stats.save_failed`, `telegram.chat_prefs.load_failed` / `quarantined`, `triggers.trigger_invalid`, the voice errors, the R362-1283 config warning).

## 0.36.2rc3 scenarios

0.36.2rc3 adds three fixes on top of rc2 and carries rc2's batch to the fleet (rc2 was never rolled out): `/export` labels Claude's cost as the session total (#1266), the stream-idle auto-retry budget guard compares Claude's per-run cost with `max_cost_per_run` instead of the session total (#1322), and the deprecated Gemini and AMP runners spawn with the env allowlist instead of the whole service env (#1354). Claude chat (`-5284581592`) unless a row says otherwise. Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1266 `/export` cost scope (Claude) | `/new`, `Reply with the single word ONE`; after the final, `Reply with the single word TWO` (same session, so the second result's cost is cumulative); then `/export`. Then in the OpenCode chat (`-5200822877`): `Reply with the single word OK`, then `/export` | Claude's export usage line reads `**Usage:** $X (session total) · N turns · Ys (last run)`, with `$X` at least the first run's cost and never labelled `last run`. The OpenCode export is unchanged: `… · last run` | `/export` logs no error; both Claude runs `runner.completed ok=True` |
| R362-1322 | unit-only: `tests/test_exec_bridge.py::test_1322_budget_guard_uses_claude_per_run_delta` and the `572` stream-idle auto-retry tests. A Type-A stream-idle stall can't be triggered reliably by hand | — | — |
| R362-1354 | unit-only: `tests/test_1354_gemini_amp_env.py`. Gemini and AMP are deprecated and excluded from every tier | — | — |

**Required for 0.36.2rc3:** everything required for 0.36.2rc2 (rc2 was attested but never rolled out, so rc3 delivers its batch), plus R362-1266. R362-1322 and R362-1354 are unit-only.

## 0.36.2rc4 scenarios

0.36.2rc4 is the bug sweep on top of rc3 (18 issues, PR [#1387](https://github.com/littlebearapps/untether/pull/1387)) plus the release-guard hardening (#1242, #1390: maintainer tooling, covered by the guard's hook tests). Chats: Claude `-5284581592`, Codex `-4929463515`, OpenCode `-5200822877`, Pi `-5156256333`, Antigravity `-5540298446`. Logs: `journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "<pattern>"`.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1375 Stop hook keeps the answer (Claude) | Add a project Stop hook to `test-projects/test-claude/.claude/settings.local.json` that returns `additionalContext` once (a marker file stops it firing twice), e.g. "Also say BOARD UPDATED". `/new`, `What is 17*23?`. Repeat once as a live-session follow-up, then remove the hook and run once more | The final shows `17 × 23 = 391`, a blank line, then the follow-up (`BOARD UPDATED`); the follow-up turn does the same; the hook-free run is unchanged. If Claude restates the answer itself, nothing is prepended | `claude.stop_hook.answer_kept` on the hook runs only |
| R362-1368 Workspace on agy 1.5 and later (Antigravity) | Workspace mode, `/new`, `List the files in this project, then read README.md` | The final says Workspace has no tool to list or search, quotes the README, and points to Full access then `/new` | a `read_file` tool row; no unknown-tool or tool-name-conflict error |
| R362-1365 captioned upload (Claude) | Send a small text file with the caption `Summarise this file` | The file is saved and the caption runs as the prompt. The outage path (getFile timeout, then "the message wasn't sent") is unit-only: `test_1365_*` | no `failed to fetch file metadata` |
| R362-1373 unreadable prefs file | `/planmode on` in a test chat; `chmod 000` the dev chat-prefs file and `touch` it; `/planmode show`, then `/planmode off`; `chmod 600` it and restore the mode | `show` still shows the saved override; `off` replies "error: couldn't save this setting: the chat settings file can't be read right now, so nothing changed." | `command.failed` at **warning**, no traceback |
| R362-1369 `/model clear` on a resumed thread (Codex app-server) | `transport = "app-server"`. `/model set gpt-nonexistent`, `Reply OK` (fails with the model-not-found hint), `/model clear`, `Reply OK` (no `/new`) | The hint names `/new`; the second `Reply OK` answers on the same thread | `runner.completed ok=True model=<Codex config model>` |
| R362-1370 `/usage` after a cancelled first run (Codex app-server) | `/new`, a long prompt, `/cancel` before any usage arrives; `Reply OK`; `/usage` | The usage line reads "(includes an earlier run that ended before reporting usage)", never "outside Untether"; the limits line doesn't mention exec mode | `usage.token_delta source=unreported_runs` |
| R362-1371 `/export` after a cancel (Codex) | U6 (cancel while a command runs), then `/export` | The card shows the command ✗, and the export closes the same action with ✗ (not ▸) | `command.attachment_sent command=export` |
| R362-1372a typed answer (Claude) | Ask Claude to use AskUserQuestion with colour options; type `Green` instead of tapping | The question row closes as `✓ ask user` | — |
| R362-1372b `/new` after the final (Pi) | `Reply OK`; send `/new` about 1 s after the final lands | "🧹 cleared stored sessions…" with no "cancelled run" | `new.cancel_scope delivered_teardown=1` |
| R362-1372c cancel note (Antigravity, Full access) | Ask for a background command (`sleep 60` started in the background) and `/cancel` before the gate's Stop fires | The note reads "Cancelled while background work was still running…"; it claims agy was holding its answer only after a Stop with `fullyIdle:false` | `antigravity.gate.stop fully_idle=…` at info |
| R362-1323 per-run budget alert (Claude) | Dev config: `[cost_budget] enabled = true`, `max_cost_per_run = 0.60`, `auto_cancel = true`. Two turns in one live session whose costs together pass $0.60 while the second alone stays under (e.g. two long file reads). Restore the config after | The reply whose run total reaches the cap carries `🛑 budget` and "🛑 Stopped: run cost $X passed the per-run budget $0.60"; earlier replies have no suffix | `cost_budget.run_stopped`, then the session closes |
| R362-1271 open fence in a list item (Claude) | `Reply with exactly this and nothing else:` then `1. Run:`, an indented ```` ```sh ```` line and `make test`, with no closing fence | The code entity covers only `make test`; the footer renders outside it | — |
| R362-1270 | Unit-only: `test_1270_shutdown_mid_redelivery_never_posts_twice`, `test_1270_shutdown_between_chunks_keeps_only_the_rest`. Regression: R362-1207b (one final after a restart mid-outage) | — | — |
| R362-1267 `/cancel` with a Codex plugin job (Claude, **costs one short Codex job**) | R362-1186b's steps | One reply: `⏹ Stopped 1 background task: Codex Task …`; no "nothing running" line | `claude.live_session.hold reason=codex_plugin_job jobs=1`; no `cancel.idle_session_closed` |
| R362-935 cancel a held follow-up (Claude) | `/queue` (follow-up mode); start a ~40 s Bash turn (`for i in $(seq 1 40); do sleep 1; done`); send `Reply QUEUED` while it runs; tap the queued card's Cancel before the turn ends | Toast "dropped from queue."; the card shows cancelled; `QUEUED` never runs | `scheduler.injecting_job_dropped` |
| R362-945 late approval tap (Claude, group chat) | Trigger an approval (default mode, a `Write`); tap Approve then Deny within about a second | Deny gets only the toast "Already answered — approved"; no `ℹ️ Already answered` line in the chat; nothing applied twice | `claude_control.already_handled action=deny first_action=approve` |
| R362-845 `/cancel` with an approval pending (Claude) | Trigger an approval and leave it unanswered; `/cancel` | The card ends cancelled with "Permission request withdrawn" and its buttons gone; no extra model call | `claude.interrupt.sent request_id=ut_interrupt_<sid>_1`, `control_request.cancelled_by_cli`, `claude.interrupt.result waited_s=` under 5, then `claude.live_session.stdin_closed reason=cancel` (never `error`, [#1441](https://github.com/littlebearapps/untether/issues/1441)) |
| R362-837 | Unit-only (opt-in `[watchdog] control_request_cli_probe`, default off): an unanswerable request can't be forced by hand | — | — |
| R362-1172, R362-1376 | Unit-only: `test_1172_nested_agent_without_flag_runs_foreground_and_never_holds`; the Claude drift test pins `recurringMaxAgeMs = 2592000000` (CLI 2.1.330) | — | — |

**Required for 0.36.2rc4:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4 and C6), CX-1…CX-10 with Tier 1 on Codex over both transports, and every R362 rc4 row above (R362-1270, R362-837, R362-1172 and R362-1376 are unit-only). Regression spot-checks for the areas rc4 touched: R362-1207a/b (pending finals), R362-1186b (live-session hold), R362-1266 (export), R362-1272a/b (agy file tools), R362-1176 (cancel) and B4. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose (the R362-1373 warning, the R362-1369 model error).

## 0.36.2rc5 scenarios

0.36.2rc5 adds the rc5 bug sweep (9 issues, PR [#1395](https://github.com/littlebearapps/untether/pull/1395)), Codex approval cards and tiers (#963, #421, #1394; PR [#1396](https://github.com/littlebearapps/untether/pull/1396)), Codex usage, reasoning and web search (#966, #846, #1360, #423; PR [#1397](https://github.com/littlebearapps/untether/pull/1397)) and trigger run budgets with quiet end (#1125, #1220; PR [#1398](https://github.com/littlebearapps/untether/pull/1398)). Chats as in rc4. The Codex feature rows are in the Codex app-server tier (CX-11…CX-21c, CX-38…CX-41); the trigger rows are TR-1125a–f and TR-1220a–d under Triggers (#1120 … rc5: #1125, #1220).

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1383 `@mention` isn't a branch (OpenCode) | `@alice reply with just PONG` in a project chat where `alice` isn't a branch | Replies PONG; no worktree or branch created (`git -C <project> branch --list alice` is empty) | `branch=None` on the run |
| R362-1388 RAM hold (Claude) | Dev config: `prespawn_ram_block_mb` above the host's free RAM. `/new`, `Reply PONG`; after the hold reply, restore the limit. Repeat, and `/cancel` during the hold. Restore the config after | ⏳ hold reply, then PONG once memory "frees" (the hold reply is deleted); the cancelled one never runs | `prespawn.ram_hold.started`, `prespawn.ram_hold.ended outcome=freed`; then `outcome=cancelled`, `handle.cancelled_before_start` |
| R362-1381 quarantine DM | R362-1277a | The admin DM "⚠️ Saved settings were reset" names the file, the backup and an `mv` restore command | `telegram.chat_prefs.quarantined`, then `triggers.config_notice.sent` |
| R362-1393 restated answer (Claude) | R362-1375's Stop-hook steps, with a hook whose follow-up restates the answer | `17 × 23 = 391` appears once, then the follow-up | `claude.stop_hook.answer_kept` |
| R362-1380 not logged in (Claude, dev only) | Dev-unit drop-in `CLAUDE_CONFIG_DIR=<empty dir>`, restart from a terminal, `Reply OK`; remove the drop-in and restart | The error final carries 💡 "Claude Code on lba-1 isn't logged in…" with the recovery steps | — |
| R362-1384 auto-rejected permission (OpenCode) | `read /nonexistent/file/path and tell me what it says` | `error · opencode` naming `external_directory (/nonexistent/file/*)` and the `opencode.json` `permission` setting | `opencode.permission.auto_rejected`, `runner.completed ok=False` |
| R362-1386 summary event (Codex app-server) | `transport = "app-server"`, U1 | — | `session.summary … last_event_type=turn/completed` |
| R362-1385, R362-1382 | Unit-only (#1385 needs a retryable provider error); #1382 is a row-text fix to R362-1121a | — | — |

**Required for 0.36.2rc5:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4 and C6), CX-1…CX-10 with Tier 1 on Codex over both transports, the rc5 Codex rows CX-11…CX-17, CX-19, CX-19a, CX-19c, CX-20…CX-20c, CX-21…CX-21c and CX-38…CX-41 (CX-18 needs a second account and CX-19b an empty `CODEX_HOME`: both unit-tested), TR-1125a–f, TR-1220a–d, and every R362 rc5 row above. Regression spot-checks for the areas rc5 touched: R362-1375 (Stop hook), R362-1277a (prefs), R362-1207a/b (pending finals), R362-1176 (cancel), TR-1120a and TR-1118a (triggers) and B4. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose (`ram_blocked`, the quarantine, `trigger.max_elapsed.*`, `cost_budget.*`, the CX-21c reload refusal, the R362-1380/1384 errors).

## 0.36.2rc6 scenarios

0.36.2rc6 adds the Codex app-server nested-repo trust fix (#1408, PR [#1415](https://github.com/littlebearapps/untether/pull/1415)), the rc6 bug sweep (#1409–#1412, PR [#1416](https://github.com/littlebearapps/untether/pull/1416)), the session compaction count (#1182, PRs [#1417](https://github.com/littlebearapps/untether/pull/1417) and [#1418](https://github.com/littlebearapps/untether/pull/1418)), Codex app-server live sessions, steer and `/compact` (#964, PRs [#1419](https://github.com/littlebearapps/untether/pull/1419), [#1420](https://github.com/littlebearapps/untether/pull/1420), [#1422](https://github.com/littlebearapps/untether/pull/1422), [#1426](https://github.com/littlebearapps/untether/pull/1426) and [#1427](https://github.com/littlebearapps/untether/pull/1427)), Antigravity "Trust current config" for Ask me (#1032, PR [#1421](https://github.com/littlebearapps/untether/pull/1421)) and Antigravity live sessions behind `[antigravity] live_sessions`, off by default (#977, PRs [#1423](https://github.com/littlebearapps/untether/pull/1423), [#1424](https://github.com/littlebearapps/untether/pull/1424), [#1428](https://github.com/littlebearapps/untether/pull/1428) and [#1429](https://github.com/littlebearapps/untether/pull/1429)). Chats: Claude `-5284581592`, Codex `-4929463515`, OpenCode `-5200822877`, Pi `-5156256333`, Antigravity `-5540298446`.

### Session compaction count (#1182)

Both phases: 1182-1 (core + Claude) and 1182-2 (Codex app-server, Pi, Antigravity). Logs:
`journalctl --user -u untether-dev -o cat --since "30 minutes ago" | grep -E "session\.compaction_counted|claude\.compaction|antigravity\.compaction|codex\.compaction|runner\.completed"`.
A Claude `/compact` only works inside the 60 s live window until [#834](https://github.com/littlebearapps/untether/issues/834).

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| R362-1182a first compaction (Claude) | `/new`, U1, then within 60 s `/compact` | The `/compact` final header ends `· 🗜️ 1`; the next prompt's header ends `… · N% ctx (1)` | `session.compaction_counted engine=claude session_id=<sid> count=1 action_id=claude.compaction.<n>` |
| R362-1182b second compaction | Within 60 s of the next answer, `/compact` again, then a prompt | `(2)` after the % | `count=2`; `runner.completed … session_compactions=2` |
| R362-1182c restart | Restart `untether-dev` **from a terminal** (a script file, not from inside a dev-bot run); reply to the last answer | Header `… % ctx (2)` | `runner.completed … session_compactions=2`; no new `session.compaction_counted` |
| R362-1182d `/new` | `/new`, U1 | No bracket, no `🗜️` in the header | No `session_compactions` on `runner.completed` |
| R362-1182e toggle | `[progress] show_context_usage = false` (hot reload), reply in the 1182b session; revert | Neither the % nor the count | — |
| R362-1182f Antigravity `/compact` | Antigravity chat: re-run AG-60a, then AG-60b | AG-60a's final header ends `· 🗜️ 1` (or `~N% ctx (1)`); AG-60b header `~N% ctx (1)` | `antigravity.compaction manual=True`, `session.compaction_counted engine=antigravity count=1` |
| R362-1182g Codex app-server | Codex chat on `transport = "app-server"`: re-run CX-5, then a follow-up | CX-5 header shows `(1)` once the % returns, or `(N)` if CX-5 compacted N times; the follow-up keeps `(N)` | `codex.compaction.completed count=N`, `session.compaction_counted engine=codex count=N` (N is usually 1) |
| R362-1182h Pi (best effort) | Pi chat: re-run R362-1239, trust step and high `reserveTokens` included | Header `· 🗜️ 1` (Pi has no %) | `session.compaction_counted engine=pi count=1` (R362-1239's settings fire it) |
| R362-1182i no compactions | U1 on Claude, Codex (exec and app-server), OpenCode, Pi and Antigravity | No bracket and no `🗜️` in any header | No `session.compaction_counted`; no new WARN (`session.compaction_count_failed` absent) |
| R362-1182j agy automatic (optional, costs ~100k flash tokens) | Antigravity chat with `AGY_CLI_AUTO_COMPACT_OVERRIDE=20K` in the dev unit's environment, model `gemini-4-hydrogen-low`: `/new`, then ask agy to read a ~18 KB file in full with `read_file` (one call) | The header gains `(1)`; no new row | `antigravity.compaction manual=False`, `session.compaction_counted engine=antigravity count=1`. Remove the override afterwards |

Also re-run R15-19c (its final header now ends `· 🗜️ 1`) and R15-19e (an automatic compaction is counted the same way, best effort).

### Antigravity live sessions (#977)

Antigravity chat (`5540298446`, Bot API `-5540298446`), project `antigravity-test`, **Workspace** unless the row
says otherwise, `/new` first. The dev config needs `live_sessions = true` under `[engines.antigravity]` (it
hot-reloads; edit only that line and put it back afterwards). Logs:
`journalctl --user -u untether-dev -o cat --since "<UTC time>" | grep -E "antigravity\.live_session|subprocess\.(spawn|exit)|runner\.completed|antigravity\.steer"`.
Process check: `pgrep -af '^/home/nathan/.local/bin/agy'` (a plain `pgrep -fa "agy --input-format"` also matches
the shell running it). The numbers start at AG-62 because AG-61 is the #1032 trust row.

| ID | Steps | Expected in Telegram | Expected log signature |
|---|---|---|---|
| AG-62 warm follow-up | `Reply with exactly: ONE`; once it answers, wait about 10 s, then `Reply with exactly: TWO` | Two finals with the same resume line; the second arrives in about 3 s and its footer carries `✓ turn complete` | One `subprocess.spawn` (args start `--input-format stream-json`, no `--conversation` after `/new`) preceded by `antigravity.live_session.eligible warm=True reason=ok`; for TWO: `antigravity.live_session.written queued=False`, `antigravity.live_session.injected source=scheduler`, `antigravity.live_session.turn_started`, `live_turn.started reason=followup`, `runner.completed` |
| AG-62b follow-up during the first turn ([#1737](https://github.com/littlebearapps/untether/issues/1737)) | `/new`, then `Read README.md, list the files in this folder, then reply with exactly: ONE`; while it works, `Reply with exactly: TWO`. Repeat with `/new`, and with `/cancel`, sent mid-turn once TWO is queued | TWO is answered a few seconds after ONE, not about 60 s later. `/new`: TWO's card says it was dropped. `/cancel`: TWO still runs, on the same conversation | One `subprocess.spawn`; `antigravity.live_session.injected source=scheduler` within about 0.5 s of ONE's `runner.completed`; no `closing reason=idle_no_tasks` before it. `/new`: `new.queue_dropped`. `/cancel`: a second `subprocess.spawn` with `--conversation=<same id>` after the first `subprocess.exit` |
| AG-63 idle close | After AG-62, send nothing for 70 s | Nothing (the idle close is silent) | 60 s after TWO's answer: `antigravity.live_session.closing reason=idle_no_tasks`, `subprocess.exit rc=0`, `antigravity.gate.closed steers_undelivered=0`, `antigravity.live_session.closed reason=idle_no_tasks turns=2`, `session.summary followup_turns=1`; `pgrep` shows no agy. Note whether a daemon started in the turn survived (R8; not exercised in Workspace, which has no shell) |
| AG-64 options change | Warm session (one prompt), then `/model set gemini-4-hydrogen`, then `Reply with exactly: FOUR` | FOUR answered; the footer shows the new model | On the prompt: `antigravity.live_session.closing reason=options_changed`, `antigravity.live_session.options_changed closed=True`, `subprocess.exit rc=0`, `antigravity.live_session.closed reason=options_changed`, then a new `subprocess.spawn` with `--conversation=<same id>` and `--model=gemini-4-hydrogen` |
| AG-65 cancel mid-turn | Warm session, then `Write a 1500-word essay about the history of rivers. Do not use any tools.`; `/cancel` as soon as `antigravity.live_session.turn_started` is logged; then `Reply with exactly: FIVE` | The essay's message reads `cancelled · antigravity`; FIVE is answered with the same resume line | `cancel.requested`, `antigravity.live_session.steer_window_closed reason=cancel`, `subprocess.exit rc=1 reason=teardown`, `session.summary cancelled=True`, `live_turn.cancelled`; for FIVE a new `subprocess.spawn` with `--conversation=<same id>` (a cold resume) |
| AG-66 steer into a warm turn | Warm session, then `Read README.md, then list the files in this folder, then read README.md again, then reply with its first line.`; while it works `/steer Also end your reply with the word PINEAPPLE.` | `↪️ Steered into the current run.`; one final, ending PINEAPPLE, with `✓ turn complete` | `antigravity.live_session.injected` for the prompt, then `antigravity.steer.queued`, `steer.written explicit=True mid_turn=True`, `antigravity.steer.injected count=1`, `antigravity.steer.delivered`; one `runner.completed`, no extra turn |
| AG-67 one-shot modes | Switch on. (a) `/compact` with a warm session idle. (b) `/config` → Permission mode → Plan first, a planning prompt, then Deny. (c) Ask me, `/new`, `Reply with exactly: ASK` (trust the project's agy config first if it has any Untether doesn't manage, and revoke it afterwards). (d) a short-lived `run_once = true`, `* * * * *` cron with `project = "antigravity-test"` and `chat_id = -5540298446`; remove it afterwards | (a) agy 1.6.x offers no headless `/compact`: the "Compaction isn't available" notice, and nothing is compacted (agy 1.3.5 to 1.5.18: `🗜️ Context compacted (manual)`). (b) the plan card. (c) ASK. (d) the `⏰ Scheduled` run's answer | (a) `antigravity.live_session.closing reason=compact`, `.closed reason=compact`, then `antigravity.compact.unavailable` and no spawn (agy 1.3.5 to 1.5.18: `eligible warm=False reason=compact`, a spawn without `--disable-slash-commands`, `antigravity.compact.done`). (b) `warm=False reason=mode_plan`. (c) `warm=False reason=mode_ask`. (d) `warm=False reason=unattended`. Each of (b) to (d) is one spawn whose `subprocess.exit rc=0` follows its answer within seconds |
| AG-68 `/continue` with a warm session | Warm session idle, then `/continue` | A normal `/continue` answer on the same conversation | `antigravity.live_session.closing reason=continue`, `antigravity.live_session.continue_closed closed=1`, `subprocess.exit rc=0`, `antigravity.live_session.closed reason=continue`, then `antigravity.continue.resolved` and one new spawn; never two agy processes (sample `pgrep` every second) |
| AG-69 switch off | Set `live_sessions = false`, then repeat AG-62 (`OFF1`, `OFF2`); then AG-1. Set it back to `true` | Two finals with no `✓ turn complete`; AG-1 as its row | Two `subprocess.spawn` lines, each followed by `subprocess.exit rc=0` right after its answer; **no** `antigravity.live_session.*` line at all |
| AG-70 queue after a config change | Workspace, live sessions on, then again with them off, then in Plan first: a prompt that reads several files and then adds a harmless named group to the project's `.agents/hooks.json`; while it works, send `Reply with exactly: TWO`. (a) Tap **Run anyway**. (b) Repeat and send a third message instead. (c) Repeat and tap **cancel** on the held card. (d) The same two prompts without the config edit. (e) The same as the first step in Full access. (f) With an empty queue, make the config edit, then send a message as soon as the final arrives. (g) With a held card up, have a run in another chat of the same project change the file again, then tap the first card. Restore the file afterwards | The final carries the ⚠️ changed row and TWO's card becomes `⏸ Held: …`; nothing runs until (a) or (b), and in (b) TWO runs before the third message. (c) drops it. (d) and (e): TWO starts by itself, as fast as before. (f) runs without a hold. (g) holds again and the card lists both changes | `antigravity.workspace_config_changed set=agy`, `scheduler.jobs_held count=1`, `held_jobs.run_anyway started=True`; (d), (e): no `scheduler.jobs_held` |
| AG-74 `/planmode` with an unknown option ([#1787](https://github.com/littlebearapps/untether/issues/1787)) | `/planmode ask` in an Antigravity chat, then `/planmode show` | The usage line lists on, off, show and clear only, and points to `/config` → Permission mode for Ask me and Full access; `show` gives the same mode as before | No `planmode.set` |

Run 2026-11-27 on `5985d502` (agy 1.5.18), all **PASS**: AG-62 TWO answered in 3.2 s from the same process;
AG-63 closed at exactly 60 s with rc 0; AG-64, AG-65 (rc 1 from the SIGTERM, then a cold resume), AG-66 (one final
ending PINEAPPLE), AG-67 (a) to (d), AG-68 (at most one agy at any sample) and AG-69 as expected. Regression in the
same run: B-LIVE-1 and B-LIVE-3 on Claude (one spawn for the whole exchange, follow-up answered in 2 s, wake after)
and AG-1 with the switch off, all PASS. A `/cancel` mid-turn logs no `antigravity.live_session.closed` line (the
run ended, not an Untether close); that is expected.

**Required for #977:** AG-62…AG-69, B-LIVE-1, B-LIVE-3 and AG-1 with the switch off.

Attestation run 2026-11-27 on `44a7a284`, 0 FAILs. Every required row PASS except AG-61h (trusted half only) and AG-57 (delete step not run), both PARTIAL. AG-54(a), AG-56 and AG-61f SKIP: they need the leftover agy test hook removed or the gate plugin toggled by hand, and AG-61f also needs a second, non-admin account. R362-1182j not run (optional). CX-29, CX-30, B-LIVE-4…7 and AG-61b, AG-61d, AG-61e and AG-61g ran for the first time. New issue: [#1431](https://github.com/littlebearapps/untether/issues/1431).

**Required for 0.36.2rc6:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4 and C6), CX-1…CX-10 with Tier 1 on Codex over both transports, and every R362 rc6 row above. Per issue: #1408 CX-41 a–e and CX-11; #1409–#1411 C1, C2, C4, S9, T8, S7, T2, T3, R15-2a–d, R362-1266 and AG-14f; #1412 CX-11 (gates item 1), TR-1412a–c and TR-1125c; #1182 R362-1182a–i, R15-19c and R15-19e (R362-1182j optional); #964 CX-22…CX-30 on `transport = "app-server"` plus B-LIVE-1…B-LIVE-7 on Claude; #1032 AG-61, AG-61b…AG-61h and the AG-49, AG-50, AG-54, AG-56 and AG-57 regressions; #977 AG-62…AG-69 with `[antigravity] live_sessions = true` and AG-1 with it off. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose.

## 0.36.2rc7 scenarios

0.36.2rc7 is the wrap-up rc: live-session fixes (#1433, #1431, #1425, #1251, PR [#1436](https://github.com/littlebearapps/untether/pull/1436)), Codex plan mode, plan card and Plan-mode question buttons on app-server (#965, PRs [#1437](https://github.com/littlebearapps/untether/pull/1437) and [#1440](https://github.com/littlebearapps/untether/pull/1440); rows CX-31…CX-37 above) and the error-message audit, slice A (#1196, PR [#1438](https://github.com/littlebearapps/untether/pull/1438)). Chats: Claude `-5284581592`, Codex `-4929463515`, OpenCode `-5200822877`, Pi `-5156256333`, Antigravity `-5540298446`.

| ID | Steps | Pass |
|---|---|---|
| R362-1433c Codex follow-up re-check | Codex chat, `transport = "app-server"`, Full auto, `/queue`: send "Run `python3 -c \"import time; time.sleep(60)\"`, then say done"; ≥ 6 s later queue "create /tmp/r1433.txt with hi"; while the first turn still runs, `/config` → Approval policy → Ask me | At turn end `codex.live_session.stdin_closed reason=options_changed` (no write into the old process); the follow-up resumes with `ask me` in the footer; `/steer` and Full auto restored after |
| R362-1431 transport switch | Codex chat, app-server, any message; while the session is idle (< 60 s) set `transport = "exec"` (hot reload), send "TWO" | `codex.live_session.stdin_closed reason=options_changed` then an exec `resume` of the same thread; answer within ~10 s (not ~60 s); restore `app-server` |
| R362-1425 queued follow-up footer | Codex chat, app-server, `/queue`: a 15 s turn, queue "say hi" during it | The follow-up's footer shows ≥ `1s` (`elapsed_s` > 0), never `0s` |
| R362-1196a error next steps | Codex chat: `@../../etc hello`; `/model set zz-not-a-model`, "say hi", `/model clear` | `❌ branch name cannot contain '..'` + "Check the @branch in your message (if any)…"; the model hint alone on the error card (no second next-step line) |
| R362-1196b auto-cancel wording | `journalctl` sweep only: any `Auto-cancelled` notice sent during the run | Notice text has no `max_warnings` / `untether#322`; ends with a next step |

**Required for 0.36.2rc7:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4 and C6), CX-1…CX-10 on `transport = "app-server"`, CX-31…CX-37, the Claude plan row C3 (Pause & Outline, then Approve) and the Antigravity Plan first rows AG-41…AG-45 (shared card store), and every R362 rc7 row above. Per issue: #1433 R362-1433c (Claude half passed live in session 1); #1431 R362-1431; #1425 R362-1425; #1196 R362-1196a–b; #965 CX-31…CX-37 plus CX-11 and CX-15 inside a plan turn; #1435 AG-54(a), AG-56, the AG-57 delete step and AG-61h's untrusted half with the agy plugin's hooks file absent (AG-61f may stay a named SKIP: one Telegram account). Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose.

## 0.36.2rc8 scenarios

0.36.2rc8 fixes a live-session crash on control characters (#1221), streams `/file get` zips under the size cap (#1213) and words the resumed-session model notice plainly (#1445) (PR [#1451](https://github.com/littlebearapps/untether/pull/1451)), plus Codex follow-up cancels and small Codex fixes (#1443, #1444, PR [#1452](https://github.com/littlebearapps/untether/pull/1452)). Chats: Claude `-5284581592`, Codex `-4929463515`, OpenCode `-5200822877`, Pi `-5156256333`, Antigravity `-5540298446`.

| ID | Steps | Pass |
|---|---|---|
| R362-1221 control chars | Claude chat: "Run exactly this in bash, then `sleep 20` as a separate command: `printf '\033[mdirenv: loading ~/x/.envrc\007\n' >&2; exit 1`" (a failed tool's stderr reaches the progress card; plain `printf` to stdout may not). Repeat in the Codex chat with `sleep 15` | Tool row and final render; the session survives; no `handle.worker_failed`, no lxml `ValueError` |
| R362-1443 follow-up cancel | Codex chat, `transport = "app-server"`, live sessions on, Ask me: "say hi"; a follow-up that needs an approval ("create /tmp/r1443.txt with hi"); `/cancel` on the approval card. Repeat with the card's 🛑 Stop button | `/cancel`: `cancelled` footer, no "Send your message again" line. Card Stop: ends like a first-turn Stop, by design ([#1480](https://github.com/littlebearapps/untether/issues/1480)): header `error · codex` and "🛑 Stopped: tell Codex what to do differently in your next message."; PASS when there is **no** "Send your message again" line |
| R362-1444a exec plan refusal | Codex chat, `transport = "exec"`: `/planmode on`, any prompt; `/planmode off`; `/planmode show` | Plain refusal without the fallback line; `off` and `show` accepted on exec |
| R362-1444b steer note | Bare `/steer` in the Codex chat on app-server, then on exec | app-server: no Codex note; exec: the transport note |
| R362-1444c decline log | Log sweep across the Codex rows | `codex.app_server.unexpected_request` at INFO with `handled=True` when a handler declines |
| R362-1213 zip cap | Claude chat: an 80 MB random file in `r1213/`; `/file get r1213` | "file is too large to send." within seconds; no ~80 MB RSS jump; a small directory still zips |
| R362-1445 model clear | Claude chat: `/model set claude-haiku-5-5`, "say hi", `/model clear`, "say hi", `/new`, "say hi" | The reply says the resumed session stays on its model and to use `/new`; Haiku until `/new`, then the default |

**Required for 0.36.2rc8:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4, C6), CX-1…CX-10 on `transport = "app-server"`, CX-31…CX-37, Tier 1 T-rows for `/file get` (render.py and files.py changed), every R362 rc8 row, and #1435's AG-54(a), AG-56, the AG-57 delete step and AG-61h's untrusted half (AG-61f stays a named SKIP). Per issue: #1221 R362-1221 (Claude and Codex passed live before merge); #1443 R362-1443 (the `/cancel` half passed live; the card-Stop half is for this run); #1444 R362-1444a–c (a and b passed live; c needs a handled decline in the sweep); #1213 R362-1213 (passed live); #1445 R362-1445 (wording passed live); #1435 the AG rows above. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose.

## 0.36.2rc9 scenarios

0.36.2rc9 keeps a Claude session's context when resuming after a killed turn (#1449, PR [#1464](https://github.com/littlebearapps/untether/pull/1464)), shows a reworded Stop-hook restatement once (#1446, PR [#1465](https://github.com/littlebearapps/untether/pull/1465)), keeps Codex app-server live follow-ups on the same process after ❌ Deny and respawns on an `extra_args` reload (#1447, #1450, PR [#1466](https://github.com/littlebearapps/untether/pull/1466)), and maps codex-cli 0.172's `subAgentActivity` item to a readable row (#1448, PR [#1469](https://github.com/littlebearapps/untether/pull/1469)). Chats: Claude `-5284581592`, Codex `-4929463515`.

| ID | Steps | Pass |
|---|---|---|
| R362-1449 resume after kill | Claude chat: `/new`; "Remember the codeword PELICAN-42. Start a background Bash (`run_in_background`) running `python3 -c 'import time; time.sleep(602)'`, launch a background Agent that sleeps 300 s the same way, then run `python3 -c 'import time; time.sleep(120)'` in the foreground." While the foreground sleep runs, `kill -TERM` the dev bot's claude process (confirm its `/proc/<pid>/cgroup` contains `untether-dev.service` first). Then "continue — what is the codeword?" | Answer recalls PELICAN-42; log shows `claude.resume_guard.absorbed` (one or more with `no_query=True`) then `runner.completed ok=True num_turns≥1`; no `runner.empty_result`, `session.quarantined`, `forced_teardown_after_result` or `auto_resend_fresh`; session id unchanged |
| R362-1446 Stop-hook restatement | Claude test project: put a Stop hook in `test-projects/test-claude/.claude/settings.local.json` that prints `{"hookSpecificOutput":{"hookEventName":"Stop","additionalContext":"Log this run in NOTES.md, then give your full final summary again in your own words."}}` only when `stop_hook_active` is false. `/new`; "Give me a 25-bullet summary of this project's files." Delete `settings.local.json` and `NOTES.md` afterwards | The final shows the summary once (not twice); log `claude.stop_hook.answer_kept … restated=True`. A long answer may still split across two messages on its own length; that is not a doubled answer |
| R362-1447 follow-up after Deny | Codex chat, `transport = "app-server"`, `/config` → Approval policy → Ask me: "run curl -sI https://www.iana.org and show me the status line"; tap ❌ Deny; send "what is 2+2?" within ~3 s of the final. Twice. Restore the approval policy | Same app-server PID throughout (no new `subprocess.spawn`); no `codex.live_session.trust_changed`, no `stdin_closed`; the follow-up is answered (`injected` or `steered`). Since #1468 the follow-up is written within a few seconds of the final (no ~12 s gap between `runner.completed` and `injected`) |
| R362-1450 extra_args reload | Codex chat on app-server: "what is 3+3?"; record the app-server PID/argv. Back up `~/.untether-dev/untether.toml`, add `extra_args = ["-c", "tui.notifications=false"]` under `[engines.codex]`, wait for `config.reload.applied`; within 60 s "what is 4+4?". Restore the config; "what is 5+5?" | `options_changed` close, then a new PID whose argv has `-c tui.notifications=false`; after the restore another `options_changed` respawn without it; config identical to the backup at the end |
| R362-1448 sub-agent rows | Codex chat on app-server: `/new`; "Use a sub-agent to list every file in this project with its line count (have it run wc -l on each), wait for it, then summarise." Poll the progress card | Rows `subagent: started <name>` and `subagent: finished <name>`; no raw `tool: subAgentActivity` row; no `codex.app_server.unknown_item` |

**Required for 0.36.2rc9:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4, C6), CX-1…CX-10 on `transport = "app-server"`, CX-31…CX-37, the Tier 1 `/file get` T-rows, every rc8 row above (the rc8 attestation never ran), every rc9 row here, and #1435's AG-54(a), AG-56, the AG-57 delete step and AG-61h's untrusted half (AG-61f stays a named SKIP). Per issue, live before merge: #1449 PASS; #1446 PASS (the short-follow-up append path is unit-tested only); #1447 PASS ×3; #1450 PASS; #1448 PASS (`interacted` / `interrupted` unit-tested only). Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose.

## 0.36.2rc10 scenarios

0.36.2rc10 is a bug sweep. Antigravity: an unknown resume id on agy 1.5.20+ no longer sticks to the chat (#1471, PR [#1482](https://github.com/littlebearapps/untether/pull/1482)); agy 1.5.25 compatibility for `/compact` and the Gemini 4 model ids, plus real line breaks on `edit_file` cards (#1472, #1475, PR [#1489](https://github.com/littlebearapps/untether/pull/1489)); an empty `.git` folder is no longer a project root (#1477, PR [#1492](https://github.com/littlebearapps/untether/pull/1492)); and a hot reload of `live_sessions` or the model closes the warm agy process (#1479, PR [#1495](https://github.com/littlebearapps/untether/pull/1495)). Codex and `/config`: stale plan cards retire after `/planmode off` and `/new`, and a stale `/config` page can't change another engine's setting (#1473, #1474, PR [#1483](https://github.com/littlebearapps/untether/pull/1483)); the exec footer re-reads an expired model catalogue (#1478, PR [#1494](https://github.com/littlebearapps/untether/pull/1494)). Claude: an idle live session respawns after a hot reload of its spawn settings (#1467, PR [#1484](https://github.com/littlebearapps/untether/pull/1484)). Core: a live turn's ephemeral deletes run off the event pull, so a follow-up after ❌ Deny is no longer held for ~12 s (#1468, PR [#1490](https://github.com/littlebearapps/untether/pull/1490)); `git worktree add` and `/file get` folder zips run off the event loop (#1298, PR [#1485](https://github.com/littlebearapps/untether/pull/1485)); the liveness check re-arms for every live turn (#1313, PR [#1491](https://github.com/littlebearapps/untether/pull/1491)); errors that explain themselves skip the "send your message again" line, with hints for runner-built and fleet errors (#1439, PR [#1493](https://github.com/littlebearapps/untether/pull/1493)). Dependencies: filelock 4.3.3 for the pip-audit CVEs (#1486, PR [#1487](https://github.com/littlebearapps/untether/pull/1487)). The Antigravity gate fail-closed fix for agy 1.5.25 (#1476, PR [#1488](https://github.com/littlebearapps/untether/pull/1488), plugin v3) isn't merged yet; its row is marked pending. Chats: Claude `-5284581592`, Codex `-4929463515`, OpenCode `-5200822877`, Pi `-5156256333`, Antigravity `-5540298446`.

| ID | Steps | Pass |
|---|---|---|
| R362-1471a unknown resume | Antigravity chat: send `` `agy --conversation 00000000-1111-2222-3333-444444444444` `` with "Reply OK", then "Reply with exactly: OK" | The first reply is the "no longer exists" text; `antigravity.conversation.missing` (live: `detected_by=stderr`), no `session.resume.saved` for the fake id, `session.auto_clear_skipped reason=not_saved_session`; the second answers OK in a new conversation |
| R362-1471b stuck chat recovers | Stop `untether-dev`, back up the sessions file, set the Antigravity chat's resume to the fake id, start, send a plain message, then another; restore the file | The "no longer exists" reply plus "The saved session couldn't be resumed, so it was cleared"; `session.auto_cleared`; the next message works |
| R362-1473 stale `/config` page | Codex chat: `/config` → Approval policy, leave it open; `/agent set claude`, `/planmode on`; on the old page tap Safe, then Clear override; `/agent clear` afterwards | Both taps toast "Out of date, nothing changed"; the page is unchanged; no `config.permission_mode.cleared`; `/planmode show` still says plan |
| R362-1474a plan card after `/planmode off` | Codex chat on app-server: `/planmode on`, a plan prompt, don't approve; `/planmode off`, "what is 2+2?" | `review_card.retired`; the card reads "ℹ️ No longer current — nothing was changed." with no buttons |
| R362-1474b plan card after `/new` | As 1474a with `/new` instead of `/planmode off`; then a new plan → ✅ Approve | The card is retired within ~1 s of `/new`; the approved card keeps "✅ Plan approved" and the implement run finishes |
| R362-1467 Claude live reload | Claude chat: "create hello.txt…"; note the warm PID and argv. Back up the dev config, add `extra_args = ["--strict-mcp-config"]` under `[engines.claude]`, wait for `config.reload.applied`, then "hello again". Start a 40 s foreground sleep and restore the config while it runs; after its final, `/queue what is 2+2?` | `stdin_closed reason=options_changed` (with `steer.fallback reason=options_changed` in Steer mode), a new PID with the flag, same session id; no close mid-turn; the `/queue` follow-up respawns without the flag; config identical to the backup |
| R362-1298a worktree add off-loop | A test project with at least one commit: add `.git/hooks/post-checkout` with `sleep 20`; Claude chat `@qa-1298-x say hi`, about 5 s later `/ping` in the Codex chat; remove the hook, worktree and branch afterwards | Pong within 1 s while `git worktree add` still runs; then the run starts in `.worktrees/qa-1298-x` |
| R362-1298b `/file get` folder off-loop | About 40,000 1 KB files in a test-project folder; `/file get <folder>`; while it zips, `/ping` and `/browse` in another chat; remove the folder | Both answer at once; the zip arrives (or "file is too large to send." over 50 MB); `file_transfer.sent` |
| AG-60g `/compact` unavailable (re-run) | Antigravity chat on agy 1.5.25: "Reply with exactly: ONE", then `/compact` twice; `/new`, `/compact` | Both replies "Compaction isn't available: …"; one `antigravity.help.probe`, `antigravity.compact.unavailable` ×2, no `runner.start`; after `/new` "Nothing to compact: …" |
| R362-1475a Gemini 4 context and effort | `/model set gemini-4-hydrogen`, "Reply with exactly: OK", `/model clear`; `/config` → Effort → Xhigh, a prompt; restore the effort | The final shows `~N% ctx`; the page says "supports low, medium, high, xhigh" with an Xhigh button; argv has `--effort=xhigh` |
| R362-1475b edit card line breaks | Remove (or trust) the test project's leftover `.agents/hooks.json` first; Ask me, Diff preview on, a multi-line `edit_file` | The card shows real line breaks, not `⟨U+000A⟩` |
| R362-1468 follow-up after Deny | Codex chat on app-server, Approval policy → Ask me: "what is 1+1?"; "run curl -sI https://www.iana.org and show me the status line", tap ❌ Deny; "what is 2+2?" within ~3 s **after the final is visible** (in a group the final can post 4–7 s after `runner.completed`; a follow-up sent before it is visible correctly gets `steer.fallback reason=result_pending`). Twice; restore the policy | `steered` or `injected`, with no `steer.fallback reason=result_pending`; same PID; the push and Denied messages are deleted; the follow-up is answered |
| R362-1468b Claude live follow-up | Claude chat: "say hi", then a second message after the final | `claude.live_session.steered` into the same PID; no leftover progress or ephemeral messages |
| R362-1313 live-turn liveness | `[watchdog] liveness_timeout = 60`, `post_result_limbo_grace = 300`. Claude and Codex (app-server): "say hi", idle 2 min; follow-up "run python3 -c 'import time; time.sleep(90)' in the foreground"; once the sleep starts, `kill -STOP` the engine PID (check its cgroup is `untether-dev`), `kill -CONT` after the warning; repeat for turn 3 on Claude; restore the config. A plain sleep can't stall: Claude heartbeats every ~30 s and Codex sends rate-limit updates every ~15 s | No stall while idle (same PID); one `subprocess.liveness_stall` per follow-up turn at ~60 s; `session.summary liveness_stalls` equals the stopped turns; the turn then finishes normally |
| R362-1477a empty `.git` above the project | Throwaway `/tmp/qa1477/proj` (a plain folder, **not** a git checkout) under an empty `/tmp/qa1477/.git`, plus `proj/.agents/qa1477-note.txt`; register it, bind the Antigravity chat, Ask me, send a prompt; tap Trust (throwaway project only) | `config_trust_offered root=/tmp/qa1477/proj paths=['.agents/qa1477-note.txt']`; after Trust the run completes |
| R362-1477b real parent checkout | Add `HEAD` to `/tmp/qa1477/.git` and send again; then remove `/tmp/qa1477`, unbind and restore the config | `config_trust_offered root=/tmp/qa1477 paths=['proj/.agents/qa1477-note.txt']` |
| R362-1439a explained errors | OpenCode chat: "read /etc/hostname and tell me what it says"; Antigravity chat: `/model set gemini$flash`, any message, `/model clear` (`/model set -bad` is now refused by the command itself) | OpenCode: the `opencode.json` rule card with no "💡 Send your message again"; Antigravity: "🛑 That model id isn't valid …", no 💡 line, nothing spawned |
| R362-1439b restart notice | Claude chat: a foreground sleep longer than 120 s (e.g. 300 s), then restart `untether-dev` from a terminal | `shutdown.drain_timeout`, then the card reads "⚠️ Interrupted by an Untether restart — send your message again to carry on."; no leftover sleep process |
| R362-1439c `/ctx` error | `/ctx set nosuchproject` | "❌ unknown project 'nosuchproject'" with the usage line; no "error:" |
| R362-1478 exec footer model | Codex chat on exec: hot-reload `extra_args = ["-c","sandbox_mode=bogus"]`, send a prompt (it fails); remove `extra_args`, wait more than 300 s, "what is 2+2?", then another; restore the transport | Run 1 logs `codex.reads.catalogue_failed` and its footer has no model; run 2 logs `codex.reads.catalogue` at spawn with no `codex.reads.usage`, and the footer and `runner.completed` show the model; run 3 triggers no further catalogue read |
| R362-1479a `live_sessions` off | Antigravity chat: `[antigravity] live_sessions = true`, "say hi" and a follow-up within 60 s; set `live_sessions = false`, "say bye"; restore | `live_session.closing` / `closed reason=options_changed`, then a new spawn on the same `--conversation` that exits after the answer; no `injected` |
| R362-1479b model reload | Warm a process, set `[antigravity] model = <another id from agy models>`, send a message; restore | A close with `options_changed`; the new argv has `--model=<id>` |
| R362-1479c reload mid-turn | Change the config while a warm turn runs (e.g. a 500-word story) | The turn finishes with `✓ turn complete`; the close happens only at the next message |
| R362-1476 gate fails closed (**pending [#1488](https://github.com/littlebearapps/untether/pull/1488)**) | Only once #1488 is merged: after the rc10 upgrade run `untether agy-gate install` (plugin v3). Ask me → "run ls in the shell". Then the crash case: temporarily break the hook's import, Ask me → "run touch /tmp/agy1476"; restore the hook and re-run `untether agy-gate install` | `ls`: an Approve/Deny card. Crash case: the step is blocked and `/tmp/agy1476` is not created. Until #1488 merges, mark it SKIP (not merged), not FAIL |

**Required for 0.36.2rc10:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4, C6), CX-1…CX-10 on `transport = "app-server"`, CX-31…CX-37 (#1474 changed the plan-card store), AG-1, AG-41…AG-45 (the store is shared with Antigravity's Plan first card, and `/new` now retires every open card in the chat), AG-60d and AG-60g on agy 1.5.25 (AG-60a–c only on an agy whose `/help` lists `compact`), AG-61 (#1477 changed the trust-offer root), AG-62…AG-69 (#1479 changed `live.py`), the trigger regressions R1–R3 (#1439 changed trigger notices), every rc10 row above, and the rc9 known-issue rows that rc10 fixes: AG-12b (#1471), AG-60a, AG-60c and AG-67(a) as AG-60g on 1.5.25 (#1472), R362-1281 (#1473), CX-37 (#1474), AG-14a (#1475), CX-20c (#1478) and AG-68/AG-69 (#1479). Also re-run the rows #1480 fixed: R362-1443's card-Stop half, and R362-1239 / R362-1182h with the trust step. Per issue, live before merge: #1471 PASS (a, b); #1473 PASS; #1474 PASS (a, b); #1467 PASS; #1298 PASS (a, b); #1472 PASS (AG-60g); #1475 PASS (a), SKIP (b: edit-card line breaks unit-tested only); #1468 PASS ×2, b PASS; #1313 PASS (`liveness_kill` unit-tested only); #1477 PASS (a, b); #1439 PASS (a–c); #1478 PASS (the 1 h catalogue expiry itself unit-tested only); #1479 PASS (a–c); #1486 CI only (pip-audit green); #1476 pending #1488. Log sweep: `journalctl --user -u untether-dev --since "<start>" -o cat | grep -iE "\[warning|\[error|traceback"` shows only the lines the rows provoke on purpose.

## 0.36.2rc11 scenarios

| ID | Steps | Pass |
|---|---|---|
| R362-1462a reply ingress | Any dev chat: reply to one of the bot's messages with `yes it-<run>`, then send a plain (non-reply) message | `journalctl --user -u untether-dev -o cat --since "<t0>" \| grep '^{"event": "approval.ingress"'` shows exactly one line for the reply, with `update_id`, your `from_id`, the `chat_id`, `reply_to_message_id`, `"text": "yes it-<run>"` verbatim and `date`; the plain message adds none |
| R362-1462b no ingress from triggers | With a test cron or webhook whose prompt is a reply-looking `yes it-<run>`, let it fire; remove it afterwards | The run happens; no new `approval.ingress` line |
| R362-1506 plan card queued during `/new` | Codex chat on app-server, `/planmode on`, a plan prompt; send `/new` the moment `codex.plan.card` is logged, before the card shows; then tap ✅ on the card if it shows buttons | The card lands (or is edited within ~1 s) as "ℹ️ No longer current — nothing was changed." with no buttons; `review_card.retired`; a tap (if you beat the edit) toasts "This plan is no longer current" and nothing runs |
| R362-1507 Effort probe | Antigravity chat: a short run, then open `/config` → 🧠 Effort within ~15 s | The page shows the model's levels; if the first probe was unparseable, a second `antigravity.effort.probe` follows ~1.5 s later; any `antigravity.effort.probe_failed` line carries `rc=` and redacted `result_error` / `stderr` |

**Required for 0.36.2rc11:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4, C6 with the Write recipes), Tier 3 T1–T10 (#1462 touched the polling loop), CX-31…CX-37 and AG-41…AG-45 (#1506 changed how plan cards retire), R362-1475a (#1507), and every rc11 row above. #1508 is CI only (a green Python 3.14 job on `dev`).

## 0.36.2rc12 scenarios

| ID | Steps | Pass |
|---|---|---|
| R362-1519 reasoning on Pi and OpenCode | Pi chat: `/config` → Reasoning, tap Minimal, send a short prompt; then `/reasoning set max` on a model without `max` support. OpenCode chat: `/reasoning set nosuchvariant`, a short prompt. `/reasoning clear` in both afterwards | Pi: `runner.start` argv has `'--thinking', 'minimal'` and the footer shows `· minimal`; the unsupported level either runs (Pi clamps) or ends with Pi's own error, never a crash or a hang. OpenCode: argv has `'--variant=nosuchvariant'`; the run either ignores it or ends with OpenCode's own error. Record which |
| R362-1515 cron stopped by a restart ([#1515](https://github.com/littlebearapps/untether/issues/1515), [#1513](https://github.com/littlebearapps/untether/issues/1513)) | Claude chat: a temporary `run_once` cron (`permission_mode = "dontAsk"`, `allowed_tools` = one long-running foreground command; Claude Code refuses a bare foreground `sleep`, so use a real ~4 min job). Once it's running, check `active_progress.json` has its `trigger` key, then restart `untether-dev` **from outside the dev instance** and sit through the 120 s drain. Optional: a temporary webhook with its own `permission_mode = "default"`. Remove both afterwards | Drain notice ends `💡 Scheduled run <id> was stopped by a restart and won't be retried; a repeating schedule runs again at its next slot.`; after start-up the progress message reads `⚠️ Scheduled run <id> was stopped…`, not "send your message again". Webhook: `trigger.unattended_approval_risk … source=webhook` |
| R362-1514 drift probes on the installed CLIs ([#1514](https://github.com/littlebearapps/untether/issues/1514)) | On lba-1: `uv run pytest tests/test_claude_cli_schema_drift.py tests/test_codex_cli_schema_drift.py --no-cov -q` | 0 failed; structural Claude probes skip with the "native build has no readable JS" reason; `test_bare_word_present` passes |

**Required for 0.36.2rc12:** the Minor tiers (Tier 7, Tier 1 on all five supported engines, Tier 2 C1, C2, C4, C6 with the Write recipes), Tier 4 O1, O2 and O9 (#1528 and #1539 changed when typed settings commands read prefs; #1519 the Reasoning page), CX-1…CX-10 and CX-31…CX-37 on app-server (#1521, #1522, #1525 changed plan finals, Full auto's sandbox and the unattended hint), AG-41…AG-45 (#1512 retires plan cards at keyboard priority) and AG-49…AG-53 (#1526 changed the gate's key folding), and every rc12 row above.

## 0.36.3rc6 scenarios

| ID | Steps | Pass |
|---|---|---|
| R363-1732 `/new` just after an answer ([#1732](https://github.com/littlebearapps/untether/issues/1732)) | Claude live session, follow-up mode Queue: a run of about 20 s; while it works, queue a follow-up that writes a marker file; send `/new` about 1 s after the answer, between `claude.live_session.injected` and the follow-up's `claude.turn.started`. At least 5 tries inside that window, sent before the answer has settled in the chat (after a few idle seconds the row passes even when broken). Then `/cancel` in the same window with `/new` about 0.5 s later, 2 tries. Repeat on Antigravity with `[antigravity] live_sessions = true` | The follow-up never runs and no file appears; its card reads "🗑️ Dropped 1 message sent just before /new…"; the answer stays; the next prompt is a new session that can't recall the old chat |
| R363-1717 `/new` and `/cancel` with a queue ([#1717](https://github.com/littlebearapps/untether/issues/1717)) | Every supported engine: a run of about 30 s with a queued follow-up, then `/new` mid-run; again with `/cancel` instead | `/new`: `new.queue_dropped`, 🗑️ card, the follow-up never runs. `/cancel`: the queued message still runs |
| R363-1733 `/continue` with a warm session ([#1733](https://github.com/littlebearapps/untether/issues/1733)) | CX-42; AG-68 started with a normal message, sent within 2 s of the answer; R362-1275a on Claude; and `/cancel` in the middle of a turn with `/continue` straight after, on Codex app-server and Antigravity | The old process is gone before the new `subprocess.spawn` on every engine (its `subprocess.exit` line can be logged up to about 0.5 s late: sample the pid if the order looks wrong); never two processes on one conversation; with nothing warm, no added delay |

**Required for 0.36.3rc6:** a delta on rc5: every row above, Tier 7, Tier 1 on all five supported engines, B-LIVE-1…7, B-RESUME, the Codex live-session and steer rows, AG-62…AG-69 and Tier 2 C1–C6.

## 0.36.3rc7 scenarios

| ID | Steps | Pass |
|---|---|---|
| R363-1744 one exit line per spawn ([#1744](https://github.com/littlebearapps/untether/issues/1744)) | Live session, `Reply with exactly: ONE`; send `/new` as soon as the answer appears (at least 5 tries on Claude), then the same with `/cancel`. Repeat on Antigravity with `live_sessions = true` and on Codex app-server | One `subprocess.exit` for each `subprocess.spawn` pid, never two; `reason=teardown` when the run was stopped. On Codex and Antigravity the line can follow the next `subprocess.spawn` by up to about 0.5 s (the watchdog's poll) |
| R363-1738 double tap on an approval ([#1738](https://github.com/littlebearapps/untether/issues/1738)) | Claude with `/planmode off`, a prompt that runs a Bash command: tap Approve, then tap the same position again within about 0.5 s (by position, not by button name). At least 5 tries, then the same on an AskUserQuestion option, a plan card and the buttons under a written plan outline (**Pause & Outline Plan** first), on Codex app-server and on Antigravity Ask me. In a group, also tap once, wait for the buttons to go and tap cancel within 1 s. Then: answer, wait 3 s after the buttons have gone, tap **cancel**; and answer, then type `/cancel` straight away | A double tap never cancels: the toast is `Already answered — approved` or `not cancelled: another button was just tapped …` (log `cancel.ignored_after_tap`), and the run finishes. The later tap and the typed `/cancel` both cancel |
| R363-243 hide the info line ([#243](https://github.com/littlebearapps/untether/issues/243)) | Every supported engine: `/config` → 🏷 Info line → Off, then a short prompt with a tool call, a run stopped with `/cancel`, and `/model set nosuchmodel` for an error card (`/model clear` after). In a chat bound to one project, still Off, ask the agent to answer with the line `dir: <another project>`, then with `dir: nosuch`, and reply to each. Then `/<another project> …` with the resume line on, and reply to its answer. In an Antigravity chat on Workspace with agy's `allowNonWorkspaceAccess` on, run two prompts. Clear and reply to a message whose 🏷 line shows another project; then the same with `[footer] show_info_line = false` | No 🏷 line on any progress, final, queued, error or cancelled card; 💰, 🔒 and the resume line still show, with a blank line above the first footer line. Both replies sent while Off run in the chat's own project, in the same session, with no "unknown project"; the reply to the other project's answer carries on in that project and the chat's own session is still there after. Both Antigravity answers show "⚠️ workspace (agy allows files outside the project)". The reply after Clear runs in the project the 🏷 line shows. Clear brings the line back |
| R363-512 OpenCode model picker ([#512](https://github.com/littlebearapps/untether/issues/512)) | In an OpenCode chat: `/config` → ⚙️ Engine & model → Choose model → a provider → Next → a model, then a prompt. Leave that page open, change the list (add or remove a provider in the project's `opencode.json`; if the host's global OpenCode config sets `enabled_providers`, list the new provider in the project file's `enabled_providers` too, or it stays hidden), wait 15 s, open the picker in a second `/config` → ↻ Refresh, then tap a model on the first page. `/agent set codex` and tap again. As a non-admin in a group, browse and pick | The list matches `opencode models` run in the project folder, and the run's 🏷 line names the picked model. Both old taps say "Out of date, nothing changed" and `/model` still shows the earlier model. The non-admin can browse but not pick. Other engines have no Choose model button |

### Trigger caps and quiet hours (#1568)

Temporary crons and webhooks on `untether-dev`, `[triggers] default_timezone` set, prompt `Reply exactly: ok`. Watch `journalctl --user -u untether-dev -o cat` for `triggers.run_skipped` and `tail ~/.untether-dev/triggers_runs.jsonl`. Remove the triggers afterwards.

| ID | Steps | Pass |
|---|---|---|
| R363-1568a cron cap ([#1568](https://github.com/littlebearapps/untether/issues/1568)) | Cron `* * * * *`, `max_runs_per_day = 2`, `chat_id` = a project chat. Wait 5 minutes; then restart `untether-dev` and wait 2 more | Two runs, then journal `capped` each minute, also after the restart. Exactly one silent `⏸️ cron:<id> reached its daily limit of 2 runs` in the admin DM, none in the project chat; `/config` → ⏰ Triggers shows `runs=2/2`; `triggers_caps.json` is `0600` |
| R363-1568b webhook cap | Webhook `max_runs_per_day = 1`; send 3 requests in parallel with `curl`, then one with a wrong secret | One `202 accepted`, two `200 {"status": "capped"}`; the wrong secret gets `401`; one run, one notice |
| R363-1568c webhook quiet hours | Webhook with `quiet_hours` around now in its own `timezone`; then change `timezone` so now is outside the window, and repeat | `200 {"status": "quiet_hours"}`, no message, journal `quiet_hours`, count unchanged; after the reload `202` and a run |
| R363-1568d defer | Cron `* * * * *`, `quiet_hours` ending about 4 minutes from now, `quiet_hours_mode = "defer"`, `run_once = true`; restart `untether-dev` inside the window | Nothing runs in the window (`deferred=True`, `"owed": true` in `triggers_caps.json`); one run in the window's end minute, then `triggers.cron.run_once_completed`. Repeat with a long run active and the restart sent just before the window ends: nothing is announced during the drain, one run after it |
| R363-1568e slot handed back | Webhook `max_runs_per_day = 1` with a `chat_id` the bot can't post in; `curl` it twice, about 40 s apart (after the send retries) | Both `202`, journal `announce_failed` twice, never `capped`; `runs` is `0` in `triggers_caps.json` |
| R363-1568f config errors | Reload with a webhook `quiet_hours_mode = "defer"`, a cron `quiet_hours = "9-17"`, and a cron with `quiet_hours` and no zone (`default_timezone` unset) | The first two are skipped with a notice naming the fix; the third loads with WARNING `triggers.quiet_hours.no_timezone` |

## 0.36.3rc8 scenarios

### Core and transport

| ID | Steps | Pass |
|---|---|---|
| R363-1756 command with a bad directive ([#1756](https://github.com/littlebearapps/untether/issues/1756)) | Get an answer in a spare project, then remove that project from the config; reply to that answer with `/continue`, then with `/ctx`. Then send `/continue /codex /codex hi`, and a normal prompt | Three error replies (`unknown project '<project>' in ctx line`, twice, then `multiple engine directives`), the normal prompt is answered, and the service's PID hasn't changed |
| R363-1755 voice prompt for another project ([#1755](https://github.com/littlebearapps/untether/issues/1755)) | Chat session mode: a prompt in the chat's own project, then a voice message sent as a reply to a final from another project (or one transcribed as `/<project> …`), then a normal prompt. Again with `/continue /<project> hi` instead of the voice message | `session.chat_context_left` for the voice message and the `/continue`; the last prompt resumes the chat's own session (same `session_id` as the first) |
| R363-1753 buttons in a topic ([#1753](https://github.com/littlebearapps/untether/issues/1753), [#1330](https://github.com/littlebearapps/untether/issues/1330)) | Forum group on project A with a topic bound to project B (`/ctx set`): in the topic, `/browse`, tap a folder, then a file; `/config` → Antigravity gate → **Re-check**. Then `/browse` in General. Repeat one `/browse` tap in an ordinary group with no topics | In the topic every page is B's and the replies stay in the topic; in General it's A's; the ordinary group behaves as before. No `browse.path_escape_attempted` |
| R363-1768 info line is per engine ([#1768](https://github.com/littlebearapps/untether/issues/1768)) | In an Antigravity chat, `/config` → 🏷 Info line; turn it Off, then send a prompt and a `/claude` prompt | The page says it applies to `antigravity` only and names `[footer] show_info_line`; the Antigravity answer has no 🏷 line, the Claude one still does |

### Pi, OpenCode and shared stream handling

| ID | Steps | Pass |
|---|---|---|
| R363-907 a line over 10 MB ([#907](https://github.com/littlebearapps/untether/issues/907)) | Put five PNGs of about 4 MB each in a scratch project. On Pi: `Open these five images with your read tool, then reply FIVE-IMAGES-OK`, then a second prompt in the same session. Repeat on Claude with a PDF or images over 10 MB in one tool result | Pi: `FIVE-IMAGES-OK` as a normal final, WARNING `runner.jsonl.line_too_long event_type=agent_end`, `pi.completed ok=True`, no `handle.runner_failed`; the second prompt resumes. Claude: the answer arrives; at most a ⚠️ "too long to read" row |
| R363-907b Codex change too large to review ([#907](https://github.com/littlebearapps/untether/issues/907)) | Codex app-server, Ask before writes: ask for a new file of more than 10 MB through `apply_patch` (hard to provoke live; the fake app-server test covers it), then a small edit in the next message | No card with Approve for the large change: `⚠️ Codex asked to edit files, but Untether couldn't show the change (it may be too large); declined`, WARNING `codex.app_server.approval_unreviewable`. The next message's edit gets its card with the diff |
| R363-1774 keys on the progress card ([#1774](https://github.com/littlebearapps/untether/issues/1774)) | Verbose on, on each engine: ask for the shell command `echo sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE && sleep 20`, then the same with `exit 1` in place of `sleep 20`, then the first again with `/cancel` while it runs. On Claude in Ask me, ask for it once more and approve it | `[secret]` in place of the key on the running, finished, failed and cancelled rows, with the command still in its code box. The approval card shows the key until you tap Approve; its row then shows `[secret]` |
| R363-1782 prompt stays out of the log ([#1782](https://github.com/littlebearapps/untether/issues/1782)) | On each engine send `Reply OK. My number is 0400 000 000`, then `journalctl --user -u untether-dev --since '2 min ago' \| grep -c '0400 000 000'` | `0` at the default log level (send it as a plain message: a reply also writes its `approval.ingress` line, on purpose, #1462); `handle.incoming` has `text_len`, `runner.start` has `prompt_len` |
| R363-1781 very long prompt ([#1781](https://github.com/littlebearapps/untether/issues/1781)) | Pi and OpenCode: a cron with a `file_read` fetch of a 200 KB text file whose last line is `The code word is KOALA.`, prompt `What is the code word?`; then `curl` a webhook with a `\u0000` in a payload field the prompt uses; then send `-x reply OK` in the chat | All runs start and answer (`KOALA`, no `embedded null byte`, `OK`); `runner.start args` has no prompt; no `handle.runner_failed` |
| R363-1300 Pi folder variables ([#1300](https://github.com/littlebearapps/untether/issues/1300)) | With `PI_CODING_AGENT_SESSION_DIR` set to an empty folder in the dev service's environment, send Pi `Remember the word KOALA`, then `Which word?` | Pi answers KOALA; the session file is directly in that folder; the first Pi run logs `env_policy.dropped engine=pi` without either name |
| R363-1553 model in the trigger journal ([#1553](https://github.com/littlebearapps/untether/issues/1553)) | OpenCode cron with `model` set and `max_elapsed_s = 60`, prompt `Run sleep 300 in the shell`; a second one cancelled with `/cancel`; then `tail -2 ~/.untether-dev/triggers_runs.jsonl \| jq -c '{outcome, model}'` | `max_elapsed` and `cancelled`, both with the cron's model, not `null` |

## 0.36.3rc9 scenarios

### Contributor fixes

| ID | Steps | Pass |
|---|---|---|
| R363-1815 cancelled and failed runs in `/export` ([#1815](https://github.com/littlebearapps/untether/issues/1815)) | OpenCode: `Reply OK`, then `Run sleep 60 in the shell` and `/cancel` while it runs, then `/export` and `/export json`. Then `/model set nosuch/model`, a prompt, `/export`, `/model clear`. Claude with live sessions: `Reply OK`, then at once `Run sleep 60 in the shell` as a follow-up, `/cancel` while it runs, `/export`. A cron with `max_elapsed_s = 60` and the same sleep, then `/export` | OpenCode: the file ends `## ✗ Cancelled` (no row for the sleep: OpenCode reports a command only once it has finished); the usage line says `last finished run`; the JSON's last event is `"type": "cancelled"`. The failed run shows its error once, with any hint under it. Claude: the follow-up's turn ends with one ending, `## ✗ Cancelled` or the engine's own. Cron: `## ✗ Stopped: time limit`, or the engine's own ending (a Claude live turn gives `## ✗ Failed`). `/usage` and `/stats` answer as before |
| R363-1808 bold in a Codex plan title ([#1808](https://github.com/littlebearapps/untether/issues/1808)) | Codex app-server, Plan first: `Plan a hello world script. Start the plan with the line "**Build hello:** add it under src/**/bin", with no heading above it`. Then tap **Keep planning** and ask for the first line ``**Build `src/**/*.py`**`` | Titles `📋 Codex's plan is ready — Build hello: add it under src/**/bin`, then `… — Build src/**/*.py`: no stray `**` and the file pattern intact |

### Core, transport, OpenCode and Pi

| ID | Steps | Pass |
|---|---|---|
| R363-1765 `/cancel` just after an answer ([#1765](https://github.com/littlebearapps/untether/issues/1765)) | As R363-1732, but send `/cancel` between `claude.live_session.injected` and the follow-up's `claude.turn.started` (at least 5 tries), then ask what the chat was about. Repeat on Codex app-server and on Antigravity with `[antigravity] live_sessions = true`. Then `/cancel` in the middle of a run with a follow-up still queued | In the window: no `claude.turn.started` after the `/cancel`, no marker file, the card reads "⚠️ The session ended before this message ran — please send it again.", no `close_grace_expired` and no `session.quarantined`; the next prompt resumes the same session and knows the context. Mid-run: the queued follow-up still runs |
| R363-1767 `/cancel` beside an idle session ([#1767](https://github.com/littlebearapps/untether/issues/1767)) | Claude chat bound to a project: get an answer with `/<other project> Reply with exactly: ONE`, then within a minute start a run of about 30 s in the chat's own project (Claude, then again on Codex) and type `/cancel` without a reply | `cancel.requested` for the working run, which ends `cancelled`; no "multiple runs active"; the idle session isn't closed. With two runs working, the "multiple runs active" reply still comes |
| R363-1773 loop jobs with the kill switch ([#1773](https://github.com/littlebearapps/untether/issues/1773)) | Claude chat, Loop on, `[loop] own_schedule = false`, `/new`: *Schedule a job every minute that replies TICK.* Watch 3 ticks with the session open. Then ask for one every 5 minutes and leave the chat alone, so that the session closes between ticks. Then a one-off: *Remind me once, in 3 minutes, with REMIND*, and leave the chat alone; repeat it while keeping the session open with short messages. Restore `own_schedule = true` | Every minute: one answer per tick, `loop.fire_left_to_cli`, no `loop.firing`. Every 5 minutes: Untether runs the job (`loop.firing`); a second answer from Claude Code's own timer is the documented limit Nathan accepted on 2026-12-26. The one-off arrives once, from Claude's own timer: `active_loops.json` has its `upstream_cron_id`, then `loop.fire_left_to_cli`, `claude.turn.native_cron_fire` and `loop.expired reason=cli_fired_live`, no `loop.firing`. Do it again with the session busy when it is due, and with Claude asked to cancel it (`loop.expired reason=…`, nothing runs) |
| R363-1779 stall notice ([#1779](https://github.com/littlebearapps/untether/issues/1779)) | Dev config `[watchdog] subagent_timeout = 60`; Claude chat with MCP servers loaded: *Run this as one Bash command: `echo start` on the first line, `sleep 150` on the second. Then run `ls`, then `sleep 60`.* Restore the setting afterwards | After `stall_threshold_selected reason=active_children`: `⏳ Bash command still running (…)` or, with no CPU use, `⏳ Bash tool may be stuck (…)`, never a child count; the `Last:` line ends with `…`. After `progress_edits.stall_recovered` the notice is deleted within about 30 s, while the run goes on. A later stall sends a new notice |
| R363-1784 edited queued message ([#1784](https://github.com/littlebearapps/untether/issues/1784)) | Queue "reply BEFORE" behind a running turn and edit it to "reply AFTER" before it starts. Queue it again, tap **cancel** on its queued card, then send "reply AFTER" | The first answers BEFORE, as the docs say. The cancelled one never runs (`cancel.queued`); the new one answers AFTER |
| R363-1783 usage-limit hint ([#1783](https://github.com/littlebearapps/untether/issues/1783)) | Pi with a local fake provider loaded by `extra_args = ["-e", …]` that answers `429` with `The usage limit has been reached`: send any message. Again with `529` and `{"message":"Overloaded"}`; then OpenCode with a provider whose error is `The response was blocked by the provider's content filter`. On both, a `403` and a provider on a closed port | The usage-limit card says to wait for the reset or switch model or engine; the 529 card says the API server is overloaded and to try again in a few minutes; the OpenCode card says to rephrase the prompt; the 403 cards name the account or API key, and the closed-port cards say connection refused. None shows only "Send your message again" |
| R363-1785 Pi retries in the export ([#1785](https://github.com/littlebearapps/untether/issues/1785)) | Pi with the same fake provider answering `503` twice, then an answer: send a message, then `/export` | The Markdown file lists `retrying provider (attempt …)` rows and `retry succeeded`, as the card did |
| R363-1789 quiet chat's session ([#1789](https://github.com/littlebearapps/untether/issues/1789)) | One run in a Codex chat, then 20 or more new sessions in other chats (`/new` between prompts), until `export.session.trimmed` is logged. Back in the Codex chat: `/usage` and `/export`. Then in a forum topic or a chat with a second busy session on the same engine: a Pi run of one quiet command (`sleep 300`), and 20 or more new sessions elsewhere in that chat while it runs, then `/export` when it ends | `/usage` still lists the run and `/export` still sends its transcript. The Pi export starts with `## Session Started (pi)` and has the command's start row, never "unknown engine" |
| R363-1806 background file after an earlier delivery ([#1806](https://github.com/littlebearapps/untether/issues/1806)) | Claude live session: *Write "one" to one.md in your outbox folder.* Once it has arrived: *Start a background Bash task: `sleep 20 && echo bg > <the same folder>/bg.md`, without `mkdir`, then tell me you started it.* Wait for the wake turn, then for the session to close (or `/cancel`). Repeat on Codex app-server and Antigravity with live sessions, asking for the second file in a second message | Both files arrive (`outbox.sent` twice, the first `outbox.delivered cleaned=False`); no "no such file or directory"; once the session has closed, the `run-…` folder is gone |
| R363-1802 delivery cut off before an automatic retry ([#1802](https://github.com/littlebearapps/untether/issues/1802)) | Not reachable by hand (it needs an empty resume and more than 60 s of file sending in one run): covered by `test_1802_a_retry_skips_files_sent_before_the_time_limit`. Live: `outbox_cleanup = false`, ask for three files in one answer, then a follow-up in the same session. Then, on Claude, Codex app-server and Antigravity with live sessions: *Start a background command that writes late.md to your outbox folder in 45 s, and answer now*, and wait for the session to close by itself | Each file arrives once; `late.md` arrives with the wake turn or when the session closes |
| R363-1836 file Telegram doesn't take ([#1836](https://github.com/littlebearapps/untether/issues/1836)) | Ask for a file of exactly 52,428,800 bytes in the outbox folder (Untether's own limit; Telegram may refuse it once the upload is wrapped). If Telegram takes it, record this row as not tested live: `test_the_chat_hears_of_a_file_telegram_refused` covers it | `outbox.send_failed`, no `outbox.sent`; one `📎 1 file couldn't be sent to Telegram:` notice naming the file and its path; the file is still there |
| R363-1828 answer with its own `dir:` line ([#1828](https://github.com/littlebearapps/untether/issues/1828)) | On one engine with the info line on: `/<other project> Reply with exactly this YAML block: name: demo, dir: dist, target: es2022, one key per line`. Reply to that answer with a plain `which folder are you in? run pwd`. Turn 🏷 Info line off and do both again. Then, in a chat with no project, the same prompt without the directive. Last, ask for an answer of about 6,000 characters whose first paragraph quotes a whole footer (`🏷 dir: <third project>` and a `↩️` line), and reply to its FIRST message | Every reply runs, with no "unknown project". With the line on, and with it off while Untether hasn't restarted, `pwd` is the other project's folder and the session is the same one. The reply to the first part runs in the chat's own project and session, never the quoted one's |
| R363-1810 directive on its own ([#1810](https://github.com/littlebearapps/untether/issues/1810)) | In an ordinary chat: tap a project, then an engine, in the command menu (or type `/<project>`, `/<engine>` and `/<engine> @<branch>`). In a forum topic, `/<other project>`, then `/ctx` (as an admin). Then a message that is only a resume line, `/continue` alone, and `/<engine>` as a reply to one of your own messages | The first group each get "Nothing was started: there's no message after …" (`prompt.directive_only`), with no `runner.start`. In the topic the reply starts "This topic now uses …" and `/ctx` agrees. The last three run |
| R363-1811 `/at` with a directive ([#1811](https://github.com/littlebearapps/untether/issues/1811)) | In a chat bound to one project: `/at 60s /<other project> run pwd`, `/at 60s /<engine> say which agent you are`, `/at 60s /<other project>` and `/at 60s run pwd` | `at.scheduled` and `at.firing` name the other project and its folder is the answer; the engine directive picks the engine; the third is refused with the usage text; the last runs in the chat's own project |
| R363-1812 quick answers behind a busy group ([#1812](https://github.com/littlebearapps/untether/issues/1812)) | In one group: three short Pi prompts (`Reply with exactly: ONE`, `TWO`, `THREE`) and one OpenCode prompt, sent within 2 s. Repeat three times. Then the same with `/cancel` on a queued run as it starts | Each `pi.completed` is followed by `runner.completed` within about 1 s, and `elapsed_s` matches the run. No card shows "starting" after its answer or "cancelled", and none stays on "queued" |
| R363-1843 `/ctx set` with a saved session ([#1843](https://github.com/littlebearapps/untether/issues/1843)) | On each of the five engines, chat session mode: *remember the word KIWI*, `/ctx set <other project>`, *which word? run pwd*, the same again, `/ctx set <first project>`, *which word?*. Then `/new` and `/ctx set <other project>` and a message. Repeat the first part in a forum topic | OpenCode and Pi: a new session in the other project, one 🆕 line (`session.kept_elsewhere`), no refusal; back in the first project the answer is KIWI; no 🆕 line after `/new`. Claude, Codex and Antigravity: KIWI every time, in the new folder |
| R363-1849 resume line pasted with its arrow ([#1849](https://github.com/littlebearapps/untether/issues/1849)) | On each engine: *remember the word KIWI*, `/new`, then paste the card's `↩️ …` line as shown, with `which word?` below it | KIWI, in the same session |
| R363-1814 verbose detail lines ([#1814](https://github.com/littlebearapps/untether/issues/1814)) | `/verbose on` on each of the five engines: *Run `ls`, read README.md, then run a command longer than 120 characters, then add a small file.* `/verbose clear` afterwards | None of the commands, nor the file read, has a second line that repeats it (Claude's read keeps `→ README.md (N chars)`). OpenCode's file edit shows no patch text |
| R363-1813 Pi resume line from another project ([#1813](https://github.com/littlebearapps/untether/issues/1813)) | Copy a Pi resume line from a chat on one project. In a Pi chat on another project send it with `what were we doing?`; then `/<first project>` on a line above it, in one message | The first card says the session belongs to another project and how to carry it on, never "archived or expired"; the chat's saved session is kept (`session.auto_clear_skipped reason=not_saved_session`). The second carries the session on |
| R363-1832 lost progress edit ([#1832](https://github.com/littlebearapps/untether/issues/1832)) | Not forced live: covered by `test_1832_only_a_transient_progress_edit_failure_is_a_warning`. After the next Telegram outage, `journalctl --user -u untether-dev \| grep -E "telegram\.(http\|network)_error"` | `kind=progress method=editMessageText` lines with a 5xx or a timeout are `[warning]` with `transient=True`; every other kind is `[error]` |

### Codex

Codex chat `-4929463515`.

| ID | Steps | Pass |
|---|---|---|
| R363-1746 exec goal over two turns ([#1746](https://github.com/littlebearapps/untether/issues/1746)) | `transport = "exec"`: `Create a goal to say ONE in your first turn and TWO in your second turn, then mark the goal complete. Say only one word per turn.` Repeat with a goal whose second turn runs `sleep 60`, and `/cancel` during it. Then a normal one-word prompt | Both answers arrive as separate messages, the second headed "🔔 Codex continued", each with its own token figure; `codex.exec.goal_turn_started turn=2`, `session.summary followup_turns=1`; the next message's token figure is not inflated. `/cancel`: a `cancelled` card for turn 2, no `sleep` left. The one-word prompt: answer within the usual time, one `subprocess.exit rc=0`, no `subprocess.stdout_held_after_exit` |
| R363-1791 goal set in a follow-up ([#1791](https://github.com/littlebearapps/untether/issues/1791)) | `transport = "app-server"`, live sessions on: `Reply OK`; within a minute, the R363-1746 goal prompt | The second goal turn (`codex.app_server.turn_started reason=unknown`) is headed "🔔 Codex continued", pushes, and replies to the goal prompt, not to `Reply OK`. The Claude chat still says "🔔 Claude continued" |
| R363-1747 `/model clear` on a resumed exec thread ([#1747](https://github.com/littlebearapps/untether/issues/1747)) | `transport = "exec"`. (a) `/model set gpt-6-luna`, `Reply OK`; `/model clear`, `Reply OK` (no `/new`). (b) `/model set gpt-rc9-bogus`, `Reply OK`; `/model clear`, `Reply OK`. (c) Repeat (b), waiting over an hour before `/model clear` (or straight after a dev-bot restart) | (a) The second footer names the Codex config's model, and the last `turn_context` in Codex's own session file (`~/.codex/sessions/…/rollout-*<thread id>.jsonl`) has the same `model` and the configured reasoning level. (b) The first run fails with a hint that names `/model`, `/model clear` and `/new`; the second answers, on the config's model. The `/model clear` reply says Codex uses its config's model in this session too. (c) As (b); `codex.reads.catalogue` is logged just before `subprocess.spawn`, whose args have `--model=` |
| R363-1790 reasoning level after plan mode ([#1790](https://github.com/littlebearapps/untether/issues/1790)) | `transport = "app-server"`, no reasoning level set in the chat; note the default level in `/config` → Reasoning. Plan first: `Plan how to create hello.txt`, tap **Approve Plan**; then `/planmode on`, `Plan it again`, `/planmode off`, `Reply OK`. Then `/reasoning set high` and the `/planmode` half again | In Codex's own session file, the `turn_context` of the approved run and of the run after `/planmode off` has `effort` = the `model_reasoning_effort` in Codex's config (not null), and `high` once the chat sets it; plan turns with no chat level still show null. Log `codex.app_server.plan_mode_reset` |
| R363-1792 tokens after a cancel ([#1792](https://github.com/littlebearapps/untether/issues/1792)) | `transport = "app-server"`: `Reply OK`; then `Run ls, then sleep 60` and `/cancel` once `sleep` is running; `/usage`; `Reply OK`; `/usage`. Repeat with live sessions on, cancelling a follow-up turn; and in Ask me, cancelling with an approval card waiting | `usage.token_delta` is logged at the cancel with the cancelled turn's `input_delta`; the next final's 🔢 figure is one short turn's, not both; `/usage` counts the cancelled run and "Last run" matches the final |
| R363-1752 spend limit hints ([#1752](https://github.com/littlebearapps/untether/issues/1752)) | Unit-only: neither limit can be triggered on purpose. If one turns up, save the raw error (Codex `codexErrorInfo`, or the agy stderr line) | Codex `gatewaySpendLimitExceeded`: Codex's message plus "Your organisation's spend limit for Codex has been reached…". agy "third-party quota reached": the quota message, `antigravity.quota.exhausted`, no retry |
| R363-1763 session button names the files ([#1763](https://github.com/littlebearapps/untether/issues/1763)) | `transport = "app-server"`, Ask before writes: `create a.txt, then append to a.txt`; tap 🔁 Allow for session: a.txt on the first card. Then ask for one patch that edits three files | The first card says later edits to this file won't ask until the Codex session closes, and the second write doesn't prompt (same run). The second card's button reads "🔁 Allow for session: 3 files" and all three are on the card |
| R363-1807 Auto-review level is readable ([#1807](https://github.com/littlebearapps/untether/issues/1807)) | `transport = "app-server"`, `/config` → Approval policy → Auto-review, `/verbose on`, in a project Codex trusts: ask Codex to remove an empty directory outside the project with `rmdir`. Then `/export` and `/export json`. Then ask for `echo "Authorization: Basic FAKEFAKEFAKE1234"` | Codex's own ⚠️ row under the 🛡️ one, and the JSON export, show `(risk: …, authorization: <level>)` with the level, not `[secret]` (an identical ⚠️ line shows once per service start). The echo's row shows `Authorization: Basic [secret]` (Codex masks `Bearer` values itself, so they don't test this) |
| R363-1845 cancel button on a follow-up's card ([#1845](https://github.com/littlebearapps/untether/issues/1845)) | Live sessions on, on Claude, Codex app-server and Antigravity (`[antigravity] live_sessions = true`): `Run sleep 30, then say A`; while it runs, queue `Run sleep 60, then say B` and send `/ctx` five times to slow the chat's edits. As soon as B starts (`live_turn.started`), tap **cancel** on its card. Repeat with a one-word follow-up and tap after its answer | "cancelling…", B ends as `cancelled` and no `sleep` is left; never "nothing is currently running for that message". After the one-word answer the old card has no button that cancels anything |

### Approval and question cards

| ID | Steps | Pass |
|---|---|---|
| R363-1816 the request stays on the card ([#1816](https://github.com/littlebearapps/untether/issues/1816)) | On Claude (auto mode with a `permissions.ask` rule for `Bash(touch *)`), Codex app-server (Ask me) and Antigravity (Ask me): start a background agent that runs ten short commands, then ask for `touch /tmp/r1816 && echo r1816-END`. Leave the card until six or more later steps have passed. Repeat with `/verbose on` and with `[progress] max_actions = 0`, and with a question of about 600 characters | The whole command, or the whole question, stays above its buttons. Claude's card opens *Claude's auto mode needs your OK* and every card has a `Reason:` line. With two waiting, `👇` marks the one the buttons answer. Approve creates the file; Deny leaves none |
| R363-1823 a long request ([#1823](https://github.com/littlebearapps/untether/issues/1823)) | Codex app-server, Ask before writes: "in one apply_patch, create 45 files f01.txt to f45.txt with five lines each and delete old.txt"; then the same with 300 files with 60-character names. Antigravity Ask me: `/verbose on`, four long commands, then an MCP call with about 2,800 characters of arguments | 45 files: no diffs, every path listed, old.txt first, Approve works. 300 files: `⚠️ +N more files not shown`, only Deny and Stop, and nothing written after Deny. Antigravity: the arguments are whole and other steps shrink; if they can't fit, `Too long to show in full` and no Approve (`render_progress.request_cut`) |
| R363-1825 SQL comments in a diff ([#1825](https://github.com/littlebearapps/untether/issues/1825), [#1834](https://github.com/littlebearapps/untether/issues/1834), [#1819](https://github.com/littlebearapps/untether/issues/1819)) | Codex app-server, Ask before writes, in a scratch repo: remove the line `-- keep out bots` from q.sql and add `++ marker`; then rename a.csv to data/b.csv. Claude, Diff preview on: "replace every foo with bar in a.txt in one edit" | The card shows both lines; the rename appears once, with no full path; Claude's card says `⚠️ Replaces every match in this file` |
| R363-1833 double tap across requests ([#1833](https://github.com/littlebearapps/untether/issues/1833)) | On Claude (Accept edits), Codex app-server (Ask me) and Antigravity (Ask me): "start two subagents; each runs one command, `touch /tmp/r1833-a` and `touch /tmp/r1833-b`". With both waiting, press Approve, then press the card's current first button again 0.5 to 1.5 s after the card changes. Three times per engine, then once with Deny and once with Allow for session (Codex) | The second tap shows *That's a new request…* and logs `callback.new_request_held`; only the first file exists. A tap more than 2 s after the card changed answers the second request |
| R363-1817 question buttons ([#1817](https://github.com/littlebearapps/untether/issues/1817), [#1818](https://github.com/littlebearapps/untether/issues/1818), [#1820](https://github.com/littlebearapps/untether/issues/1820)) | Codex app-server, Plan first: "ask me three multiple-choice questions in one request: tree, metal, cloth" (Claude: the same with AskUserQuestion; Antigravity: `ask_question`). (1) Double-tap an option of question 1. (2) Again: type an answer to question 1, then send a second message within a second, then answer question 2 by typing. (3) Again: tap Other, type, then press question 1's option on the older message | (1) Question 2 shows and isn't answered; toast, `callback.new_request_held` or `ask_question.stale_tap`. (2) The second message gets *That's a new question…*, question 3 follows, and all three answers reach the agent in one request. (3) *Already answered*. No answered question message keeps buttons |
| R363-1818 two runs' questions in one chat ([#1818](https://github.com/littlebearapps/untether/issues/1818)) | One chat, two engines (Codex Plan first and Claude), each with a question open; again in a forum topic. (1) Tap Other on the newer card and type `Wool`. (2) With both open again, type `Elm`, then `or oak` within a second, then `yes` three seconds later. Swap which engine asked first and repeat. (3) In a group with two people: each taps Other on a different card, then both type. (4) Reply `no` to the newer card. (5) Codex, three questions: type an answer to question 1, then reply to question 1's closed message | (1) Only the newer request gets `Wool`; the older one keeps its buttons. (3) Each text answers the question its sender tapped. (4) The newer request gets `no`. (5) Nothing recorded, the reply names question 2, `ask_user_question.reply_to_another_question`. While two are open, the echo ends with `Question: …`. (2) `Elm` goes to the older one, `or oak` gets *That's a new question…* and `ask_user_question.new_question_held`, `yes` answers the other |
| R363-1818b busy chat ([#1818](https://github.com/littlebearapps/untether/issues/1818), [#1817](https://github.com/littlebearapps/untether/issues/1817)) | A group chat with a question open on Codex (Plan first) and one on Claude, while a third run streams a long answer so the chat's sends are paced. (1) Type `Quince`, then `or mango` within a second. (2) Meanwhile send `/ping` in another chat. (3) Reply to each run's push (*Question from …*), to a pending reminder and to the *Type your answer* message, the newer run first; then again with the older first. (4) Reply to an approval's push while the other run's question is open. (5) An older question from one run, a newer three-question card from another: answer question 1 by a tap, by a reply to the card and by Other plus text, each time with a second message within a second, then `yes` after three seconds. (6) A question behind a waiting approval on one card: wait three seconds, type an answer | (1) `or mango` gets *That's a new question…* and is recorded for neither run, also when it's handled seconds later. (2) `/ping` answers at once. (3) Each reply answers the run whose message it is. (4) The question stays open; the text runs or queues as an ordinary message. (5) The second message is recorded for neither run; `yes` answers the oldest open question. (6) The answer is taken |
| R363-1833b request withdrawn under the finger ([#1833](https://github.com/littlebearapps/untether/issues/1833)) | Antigravity (Ask me) with two approvals waiting: let the first pass its deadline (`[antigravity] approval_timeout_s` low), and press the first button about 0.5 s after the card changes. Then press cancel just as the last request goes | Toast, `callback.new_request_held` or `cancel.ignored_after_tap`; nothing approved, and the run isn't cancelled |
| R363-1827 prompts while a question waits ([#1827](https://github.com/littlebearapps/untether/issues/1827)) | On Claude, Codex (Plan first) and Antigravity, with a question open: `/steer also add a docstring`, `/queue then run the tests`, `/<other engine> reply OK`, and a reply to an older conversation's final | None is taken as the answer and the question keeps its buttons; the first two run after it is answered, the last two start on their own. A plain message still answers it |
| R363-1793 overlapping approvals ([#1793](https://github.com/littlebearapps/untether/issues/1793)) | Claude (Accept edits), Codex app-server and Antigravity (Ask me): get two or more approvals waiting on the same card (two subagents that each run one command). Approve the first and wait 10 s; then repeat, approving each about 3 s after the last | First pass: `progress_edits.approval_moved_notify` about 5 s after the tap, a new notification, the old one gone. Second pass: no extra notification |
| R363-1794 approval notes ([#1794](https://github.com/littlebearapps/untether/issues/1794)) | Claude (Accept edits), one live session: a prompt that needs two approvals and starts a background agent whose command needs one too; approve them all, then wait 40 s after the agent's card goes | The first turn's "✅ Approved permission request" notes go when its answer arrives; the agent's note goes within about 30 s of its card. After Pause & Outline Plan, "📋 Asked Claude Code to outline the plan" stays until the plan is answered |

### Antigravity

Live-session rows need a Workspace or Full access chat and `live_sessions = true` in the Antigravity table the config already
has: `[engines.antigravity]` or `[antigravity]`. Never add the other one: with both, `[antigravity]` is ignored, its model and
`cmd` included.

| ID | Steps | Pass |
|---|---|---|
| R363-1766 blocked notice per turn ([#1766](https://github.com/littlebearapps/untether/issues/1766)) | Workspace, live sessions on, `/new`. In one session: (a) `Write X=1 to a file called .env in this folder with your file tool.` (b) `Don't use any tools. Reply with exactly: PLUM` (c) (a) again | (a) and (c) end with the ⚠️ blocked notice and there is no new `.env`; (b) is just `PLUM`. `antigravity.denied_actions` for (a) and (c) only; `antigravity.live_session.turn_started turn=2` and `turn=3` |
| R363-1786 cron without a project ([#1786](https://github.com/littlebearapps/untether/issues/1786)) | Add a one-minute dev cron with `engine = "antigravity"` and the project chat's `chat_id`, but no `project`. Let it fire once, then add `project = "…"`, let it fire again and remove it | First an error that says to add `project = "…"` to this cron, then a normal answer. On the reload that adds it: `trigger.cron.no_project` (WARNING, once); at the first fire: `antigravity.no_project_dir reason=no_project` |
| R363-1770 unknown model with live sessions on ([#1770](https://github.com/littlebearapps/untether/issues/1770)) | `/model set nosuchmodel`, `/new`, `Reply with exactly: ONE`; then `/model clear` and the prompt again | The unknown-model error card, then `ONE`. `antigravity.live_session.closed reason=start_failed` (INFO); no `antigravity.live_session.died_unexpectedly`, no `subprocess.stdout_held_after_exit` |
| R363-1749 context % on the newer models ([#1749](https://github.com/littlebearapps/untether/issues/1749)) | `/model set gemini-helium-low`, `/new`, `Reply with exactly: ONE`; again with `gemini-pro-orchestrator`; then `/model clear` | Each header ends with `~N% ctx` (1 to 4 %, measured against 512,000 tokens). No `antigravity.context.window_miss` (DEBUG) |
| R363-1751 uninstall a copied-in gate plugin ([#1751](https://github.com/littlebearapps/untether/issues/1751)) | **Never in the real home: other Untether services share that plugin.** With `bwrap`, make `/` read-only, hide the real `~/.gemini` behind an empty tmpfs, unshare the network and point `HOME` at a writable scratch folder. Inside: `untether agy-gate install --agy <path>`, delete `~/.gemini/config/import_manifest.json`, `untether agy-gate uninstall --agy <path>`. Then put a copy of the plugin folder back by hand and run `install` over it | `Uninstalled.` and the folder is gone; the second install works. Checksums of the real `~/.gemini/config` are the same before and after |
| R363-1830 context % on every live turn ([#1830](https://github.com/littlebearapps/untether/issues/1830)) | Workspace, live sessions on, `/model set gemini-4-hydrogen-low`, `/new`, then `Reply with exactly: ONE`, `… TWO` and `… THREE`, each sent within a minute of the last answer. Repeat on Claude | All three finals show `% ctx` in the header (`~1% ctx` on Antigravity), and so does each progress message once the model has answered. `antigravity.live_session.turn_started turn=2` and `turn=3`; one `subprocess.spawn` |
| R363-1831 wording ([#1831](https://github.com/littlebearapps/untether/issues/1831)) | (a) Ask me: `Read /etc/hostname with your file tool.` (b) Leave that card alone for 16 min. (c) Full access: `Start sleep 2100 in the background with run_command, then reply LONGDONE.` and look at the progress message, then again after 30 min. (d) On each engine: `Reply with exactly this line and no code marks: Made pkg/__init__.py and tests/__main__.py` | (a) The card says `read a file`, not `tool read_file`. (b) At 10 min the reminder ends `Once it has waited 15 min, the request is denied.`; at 15 min it is denied (`decision=deny source=timeout`) and the reminder goes. (c) Neither text names a limit (no `up to 30 min`), and `LONGDONE` arrives after about 35 min. Once per release also run it with `sleep 3900` and the agy plugin installed: `LONGDONE` after about 65 min, no `Child processes idle` or `No progress` notice and no `progress_edits.stall_auto_cancel`. (d) Both file names keep their underscores, and so does `src/__tests__/app.test.js`. On Claude or Codex, a card left for 10 min still ends `The session is paused, not stuck.` |
| R363-1769 tested agy version ([#1769](https://github.com/littlebearapps/untether/issues/1769)) | `agy --version` on the host, then any Antigravity prompt, one in Full access and one in Ask me with an approval | On agy 1.6.4 or older: normal answers and no `antigravity.version.newer_than_probed` in the log. On a newer one that line appears once per run: review the new version first |
| R363-1841 a cancelled prompt stays cancelled ([#1841](https://github.com/littlebearapps/untether/issues/1841)) | Full access, with live sessions on, then off. After each cancel send `What colour is grass?`, then `And the sky?`. (a) `Run: touch /tmp/r1841a.txt`, `/cancel` about 2.5 s after the run starts with live sessions off (agy needs 2 to 2.5 s to save the prompt; earlier proves nothing) and within 1 s with them on. (b) The same with `r1841b.txt` and the cancel button. (c) Live only: `Reply with exactly: ONE`, then at once `Run: touch /tmp/r1841c.txt`, and `/cancel` within 2 s of `ONE`. (d) As (a) with `r1841d.txt`, then `/new` before the question. (e) As (a) with `r1841e.txt`, but ask with `/continue What colour is grass?`. (f) As (a) with `r1841f.txt`, then `Do it after all.` (g) `Run: sleep 20; touch /tmp/r1841g.txt`, cancel while it runs | Only `/tmp/r1841f.txt` exists. Every question gets its answer; agy's closing summary may mention that it skipped the cancelled request. (a), (b), (c), (e), (f): `antigravity.cancelled_prompt.marked` at the cancel and one `.noted` with the next prompt, none for the one after. (d): `.marked`, no `.noted`. (g): neither |
