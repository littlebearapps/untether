# Runners

Runner docs describe the **engine-specific** behaviour: event shapes, JSON streaming, and integration notes.

Interactive features (approval buttons, plan mode, questions, live sessions, steer) are fullest in **Claude Code**.
**Codex** gets them on the opt-in app-server transport (`transport = "app-server"`): approval cards, Plan first with a
plan card, question buttons in plan mode, live sessions, steer, `/compact` and context %. On the default exec transport
it runs non-interactively. **Antigravity CLI** has Plan first, and with Untether's agy plugin on the host also approval
buttons (Ask me), question buttons and steer; its live sessions are opt-in. OpenCode and Pi run non-interactively.
Antigravity CLI (`antigravity`) is a separate engine from the deprecated Gemini CLI (`gemini`).

- Claude Code: [Runner](claude/runner.md), [Stream JSON cheatsheet](claude/stream-json-cheatsheet.md), [Untether events](claude/untether-events.md)
- Codex: [User guide](../../how-to/codex.md), [Runner](codex/runner.md), [Exec JSON cheatsheet](codex/exec-json-cheatsheet.md), [Untether events](codex/untether-events.md)
- OpenCode: [Runner](opencode/runner.md), [Stream JSON cheatsheet](opencode/stream-json-cheatsheet.md), [Untether events](opencode/untether-events.md)
- Pi: [Runner](pi/runner.md), [Stream JSON cheatsheet](pi/stream-json-cheatsheet.md), [Untether events](pi/untether-events.md)
- Antigravity CLI: [User guide](../../how-to/antigravity.md), [Runner](antigravity/runner.md), [Stream JSON cheatsheet](antigravity/stream-json-cheatsheet.md), [Untether events](antigravity/untether-events.md)

## Engine compatibility

Codex has two columns: **exec** is the default transport, **app-server** is opt-in per install with
`[codex] transport = "app-server"` (see [Use Codex](../../how-to/codex.md#exec-or-app-server)). It is the same
`codex` engine either way, and a chat keeps its session when the transport changes. The deprecated Gemini CLI and
Amp are [listed separately](#deprecated-runners).

| Feature | Claude Code | Codex exec | Codex app-server | OpenCode | Pi | Antigravity CLI⁸ |
|---------|:-----------:|:----------:|:----------------:|:--------:|:--:|:-:|
| **Progress streaming** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Session resume** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Cross-env resume (`/continue`)** | ✅ | ✅ | ✅ | ✅ | ✅⁵ | ✅ |
| **Model override, model in footer** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Reasoning / effort levels** | ✅ | ✅ | ✅ | ✅¹⁵ | ✅¹⁵ | ✅ |
| **Voice input, verbose progress, error hints, preamble** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Cost tracking** | ✅ | ~¹ | ~¹ | ✅ | ~¹ | ~¹ |
| **Subscription usage (`/usage`)** | ✅ | ✅ | ✅ | — | — | ~⁹ |
| **Device re-auth (`/auth codex`)** | — | ✅ | ✅ | — | — | — |
| **Pre-run approval policy** | ✅ | ~² | ✅³ | — | — | ~⁸ |
| **Approval mode in footer** | ✅ | ~² | ✅ | — | — | ✅ |
| **Interactive approvals** | ✅ | — | ✅³ | —⁶ | — | ✅¹² |
| **Plan mode** | ✅ | — | ✅ | — | — | ✅⁸ |
| **Question buttons** | ✅ | — | ~⁴ | — | — | ✅¹² |
| **Diff preview** | ✅ | — | ✅ | — | — | ✅¹² |
| **Auto-approve safe tools** | ✅ | — | — | — | — | — |
| **Plan outline gate** | ✅ | — | — | — | — | — |
| **Live sessions** | ✅ | — | ✅ | — | — | ~¹⁰ |
| **Background task list** | ✅ | — | — | — | — | ✅¹⁰ |
| **Steer follow-ups (`/steer`)** | ✅ | — | ✅ | — | — | ✅¹² |
| **Context % in status line** | ✅ | — | ✅ | — | — | ~¹¹ |
| **Context compaction shown** | ✅ | — | ✅ | —⁷ | ✅ | ~¹³ |
| **Compaction count in status line** | ✅¹⁴ | — | ✅¹⁴ | — | ✅¹⁴ | ✅¹⁴ |

¹ Token counts only; no USD cost, so `[cost_budget]` never trips.
² `/config` → Approval policy offers Full auto (default; Codex's own sandbox setting) and Safe (`--sandbox read-only`,
edits blocked). Both are pre-run policies, and only Safe shows in the footer. Ask me, Ask before writes, Auto-review
and Plan first need app-server: on exec they are refused before the run, and the session is kept.
³ Approval policy offers Full auto, Safe, Ask me, Ask before writes, Auto-review and Plan first. Ask me and Ask before
writes post approval cards (✅ Approve, 🔁 Allow for session, 📌 Always allow, ❌ Deny, 🛑 Stop) for commands, file
changes and extra permissions; Auto-review lets Codex's own reviewer decide. Untether never grants project trust, so
Full auto, Ask me and Auto-review run read-only in a project Codex doesn't list as trusted in `~/.codex/config.toml`,
with a ⚠️ row saying why. Cron and webhook runs never ask. Detail: [Codex runner](codex/runner.md#approvals-and-tiers-963-421).
⁴ Codex asks questions mostly in Plan mode, each with option buttons and "Other (type reply)". `/config` →
**Questions** turns the buttons off, but Codex can still ask and wait ([#1882](https://github.com/littlebearapps/untether/issues/1882)): `/cancel`, or `max_elapsed_s` on a scheduled run, ends it.
⁵ For OAuth subscriptions in headless mode, Pi needs `provider = "openai-codex"` in `[pi]`.
⁶ `opencode run` auto-rejects any tool your OpenCode permission rules set to `ask` (it never auto-approves) and denies OpenCode's question and plan tools. Set rules to `allow` for tools you want run unattended.
⁷ OpenCode compacts long sessions itself, but `opencode run` doesn't report it, so Untether can't show it.
⁸ `/config` → Permission mode picks Workspace (default: `--mode=accept-edits` with Untether's no-shell agent, `--agent=untether-workspace` — file tools only, so no shell, web or MCP calls and no deleting or renaming files; not a sandbox), Plan first, Ask me or Full access (`--dangerously-skip-permissions`, never the default unless you choose it). Workspace and Full access are pre-run policies, where a blocked tool (such as a file outside the project) shows a ⚠️ row. **Plan first** is agy's own `--mode=plan`; the plan is answered with Approve / Deny / Let's discuss, and Approve resumes in Workspace. **Ask me** (needs Untether's agy plugin on the host) is mid-run approval: reads and in-project edits run, and shell, web, MCP, subagents and files outside the project get Approve / Deny cards with the command or a diff. Agy hooks, plugins or MCP servers you set up yourself can be trusted for Ask me with **🔓 Trust current config…**. After switching a chat between Workspace / Plan first and Ask me / Full access, send `/new`: agy keeps a conversation on the agent it started with. Read the [terms note](antigravity/runner.md) before using a Google account sign-in.
⁹ `/usage` shows agy's quota groups and remaining AI credits on demand. With `[footer] show_subscription_usage` on, a quota line follows each answer (with it off, only once a limit reaches 70 %), built only from what the last `/usage` fetched in the past 15 minutes; a run never fetches the quota itself.
¹⁰ Live sessions are opt-in: `live_sessions = true` under `[antigravity]` keeps agy running between messages in Workspace and Full access chats (off by default; Ask me, Plan first, scheduled runs and `/compact` always start agy afresh; [details](antigravity/runner.md#live-sessions)). Background commands, timers and subagents are listed in the `⏳ background (N)` block of the progress message, from agy's stream only; there is no status message after the answer, and a daemon command can outlive the run.
¹¹ An estimate, shown as `~N% ctx`: the tokens of the latest model call against the window Google publishes for the model. Only when the chat has a model set that Untether has a published figure for; agy doesn't report a window ([details](antigravity/runner.md#context-use-n-ctx)).
¹² Needs [Untether's agy plugin](../../how-to/antigravity.md#telegram-questions-and-steer) on the host (`untether agy-gate install`). agy's `ask_question` gets the same option buttons as Claude's questions; a steer reaches the agy run before its next step; Diff preview changes Ask me's approval cards. Without the plugin, questions are skipped and follow-ups queue.
¹³ On agy 1.3.5 to 1.5.18, `/compact` runs agy's own compaction and is confirmed as `🗜️ Context compacted (manual)`, with no token figure. agy 1.5.25 and later (1.6.4 included) don't offer `/compact` headless, so Untether replies `Compaction isn't available: …` and starts nothing (`/compact` in agy's own terminal still works). agy's automatic compaction has no row of its own but is counted (¹⁴) ([details](antigravity/runner.md#compact)).
¹⁴ After the first compaction the status line shows the session's count after the %: `41% ctx (2)`, or `🗜️ 2` when there is no % (Pi always). Only successful compactions Untether saw are counted; the count survives follow-ups, resumes and restarts, and `/new` starts again at 0. Codex exec reports no compaction. Antigravity counts `/compact` and automatic compactions.
¹⁵ Pi gets `--thinking` with its own levels (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). OpenCode gets `run --variant`, whose names depend on the provider: common ones are suggested and any other name passes through.

Reasoning levels: Claude `low`, `medium`, `high`, `xhigh`, `max` (`xhigh` needs Claude Code v2.1.114+); Codex the levels
the chat's model lists (from `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent`), with Codex's own descriptions;
Antigravity `low` to `max`, narrowed to what the chat's model accepts.
OpenCode support means the 1.x CLI (npm `opencode-ai`); 2.x (`@opencode/cli`) is refused before spawning ([#970](https://github.com/littlebearapps/untether/issues/970)).

### Footer metadata line

Final messages (and progress messages once the engine reports it) end with a `🏷` line built by
`format_meta_line` in `src/untether/markdown.py`: the context (`dir: project @branch`, when bound), then
`|`, then model · effort · permission mode · trigger source, joined with ` · `. For example
`🏷 opus 5 · medium · plan` or `🏷 dir: api @main | gpt-5.5 · high · safe`. Model comes from each
engine's `StartedEvent.meta`, seeded with the model Untether passes (chat or topic override, else the engine's
configured `model`), so a run that ends before the engine reports one (cancelled early, or a model-not-found error)
still shows it ([#1155](https://github.com/littlebearapps/untether/issues/1155)); effort only from Claude, Codex, OpenCode, Pi and Antigravity overrides; the mode only from
Claude (`system/init.permissionMode`), Codex (Safe on exec; every tier but Full auto on app-server, such as `ask me` or `plan first`), Antigravity (`workspace` / `plan first` / `ask me` / `full access`) and Gemini's approval tiers. Triggered runs add
their source: `⏰ cron:<id>` / `⏰ at:<token>` for crons and `/at`, `⚡ webhook:<id>` for webhooks.

## ⚠️ Deprecated runners

Both are **deprecated and no longer supported** as of **v0.36.0**. They still
load, but get no bug or feature fixes (security and doc-accuracy fixes only),
are excluded from the release test matrix, and may be removed in a future
release — no removal is scheduled. When a cross-engine sweep breaks one, the
test is `xfail`/`skip`ped rather than the runner fixed.

- Gemini (⚠️ deprecated — upstream EOL for individual accounts 2026-06-18, [#720](https://github.com/littlebearapps/untether/issues/720)): [Runner](gemini/runner.md), [Stream JSON cheatsheet](gemini/stream-json-cheatsheet.md), [Untether events](gemini/untether-events.md)
- AMP (⚠️ deprecated — integration unmaintained, [#458](https://github.com/littlebearapps/untether/issues/458)): [Runner](amp/runner.md), [Stream JSON cheatsheet](amp/stream-json-cheatsheet.md), [Untether events](amp/untether-events.md)


What they still do (a description, not a support commitment): progress streaming, resume, model override and model
in the footer, voice input, verbose progress, error hints, the preamble and token counts (a cost only when the CLI
reports one). Neither has interactive approvals, plan mode, questions, live sessions, steer, reasoning levels or
context %.

- **Gemini CLI** runs with full access by default (`--approval-mode=yolo`). `/config` → Approval mode can switch to
  edit files (`auto_edit`: edits allowed, no shell); its "read-only" option still runs with full access. A pre-run
  policy, shown in the footer. `/continue` works.
- **Amp**'s model override maps to `--mode` (`deep` / `free` / `rush` / `smart`), and the footer shows that mode (or
  `[amp] model` as a label). `/continue` doesn't work: Amp needs an explicit thread id and has no "most recent" mode.
