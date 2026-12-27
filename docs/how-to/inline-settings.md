# Inline settings menu

Adjust Untether's behaviour without editing config files or restarting — tap buttons right in Telegram. The `/config` command opens an interactive settings menu with inline keyboard buttons, similar to BotFather's settings style. Navigate sub-pages, toggle settings, and return to the overview, all within a single message that edits in place.

## Open the menu

Send `/config` in any chat:

```
/config
```

In a group chat, anyone allowed to use the bot can open the menu and read it, but only a group admin or the creator can change a setting. Other members see `changing settings is restricted to group admins.` and nothing changes. See [Group chat](group-chat.md#the-config-menu-in-a-group).

The home page shows current values grouped under **Agent controls**, **Display** and **Routing**, with buttons arranged in pairs (max 2 per row) for comfortable mobile tap targets:

```
🐕 Untether settings

Agent controls (Claude Code)
Permission mode: on  · approve the plan first
Ask mode: on  · interactive questions
Diff preview: default  · diffs on cards

Display
Cost & usage: cost on, sub off
Verbose: off  · compact progress
Resume line: on
Info line: on

Routing
Engine: claude (default)
Model: default  · from CLI settings
Listen: all  · respond to everything
Follow-up: queue  · wait for the run
⏰ Triggers: active                    ← only when triggers are configured
Effort: default  · high

[📋 Permission mode]  [❓ Ask mode]
[📝 Diff preview]  [🔍 Verbose]
[💰 Cost & usage]  [↩️ Resume line]
[📡 Listen]        [🔁 Loop mode]
[🧠 Effort]        [⚙️ Engine & model]
[↪️ Follow-up]     [ℹ️ About]
[🏷 Info line]
[⏰ Triggers]      [⏸ Pause triggers]   ← only when [triggers] is enabled

📖 Help guides · 🐛 Report a bug
```

<!-- TODO: capture screenshot: config-menu-v035 — /config home page with 2-column toggle layout -->

!!! note "Engine-specific controls"
    The home page adapts to the current engine. **Claude Code** shows Permission mode, Ask mode, and Diff preview under "Agent controls". **Codex CLI** shows **Approval policy** (full auto / safe = read-only sandbox; on the app-server transport also ask me / ask before writes / auto-review / plan first), **Web search** and, on app-server, **Questions (plan mode only)** and **Diff preview**. **Antigravity CLI** shows **Permission mode** (workspace / plan first / ask me / full access) and **Effort**, plus **Ask mode**, **Diff preview** and **Follow-up** once Untether's agy plugin is installed on the host. **Gemini CLI** (deprecated) shows **Approval mode** (read-only / edit files / full access). Engines without interactive controls (OpenCode, Pi, Amp) skip the agent controls section entirely.

## Navigate sub-pages

Tap any button to open that setting's page. Each sub-page shows:

- A description of the setting
- The current effective value (resolved from override or default — never shows a bare "default" label, except Diff preview, whose unset state is neither on nor off: see below)
- Buttons to change the value
- A **Clear override** button to revert to the global/engine default
- A **← Back** button to return to the home page
- A **📖 Learn more** link to the matching page of the help centre (`littlebearapps.com/help/untether/…`)

## Toggle behaviour

Most settings use a **two-button selection** pattern: `[On] [Off] [Clear]` with a ✓ on the active option. Tap either button to set the value. Tapping **Clear** removes the per-chat override and falls back to the global setting.

When you tap a setting button:

1. **Confirmation toast** — a brief popup appears confirming the change (e.g. "Permission mode: off (acceptEdits)", "Verbose: on"). This uses the same toast mechanism as Claude Code approval buttons.
2. **Auto-return** — the menu automatically navigates back to the home page, showing the updated value across all settings. No need to tap "Back" manually.

### Multi-state settings

Some settings have more than two states and use a different layout:

- **Permission mode** (Claude Code) — four options shown in a 2+2+1 split: `[Off] [On]` on the first row, `[Plan-auto] [Auto]` on the second, `[Clear override]` on the third
- **Permission mode** (Antigravity CLI) — `[Workspace] [Full access]` on the first row, `[Ask me] [Plan first]` on the second (Ask me reads `🔒 Ask me — set up` until Untether's agy plugin is installed), then `[🔐 Telegram approvals]` and `[Clear override] [← Back]`
- **Approval mode** (Gemini, deprecated) — three options (read-only / edit files / full access)
- **Effort** (Claude Code) — low / medium / high / xhigh / max
- **Effort** (Antigravity CLI) — low / medium / high / xhigh / max, narrowed to the levels the chat's model accepts (none for a fixed-effort model)
- **Reasoning** (Codex) — the levels the chat's model lists (low / medium / high / xhigh, and max / ultra / persistent where the model has them)
- **Thinking** (Pi) — off / minimal / low / medium / high / xhigh / max
- **Reasoning** (OpenCode) — suggested variants (minimal / low / medium / high / xhigh / max); any other variant name works with `/reasoning set`

The active option is marked with a ✓ prefix. Tap a different option to switch.

### Engine-aware visibility

Settings are engine-specific and only appear when relevant:

- **Permission mode** — Claude Code, and Antigravity CLI with its own page: **Workspace** (default), **Full access**, **Plan first** (a plan you approve with buttons) or **Ask me** (approval buttons before shell, web, MCP and files outside the project; shown as **🔒 Ask me — set up** until [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) is installed on the host, and that button opens its status page). See [Antigravity CLI — Permission mode](interactive-approval.md#antigravity-cli-permission-mode). The page carries a ⚠️ line, and the toasts say when to send `/new`: switching between Workspace / Plan first and Ask me / Full access only applies from a new conversation (see the warning below). Codex and Gemini have their own pre-run policies instead.
- **Approval policy** — Codex CLI only. On the default exec transport: "full auto" (default, Codex's own sandbox setting) or "safe" (read-only sandbox via `--sandbox read-only`; tests, builds and cache/`/tmp` writes fail too), both pre-run policies. With `transport = "app-server"` the page has six: Full auto, Safe, **Ask me** (edits in the project on its own, asks you before network access, files outside the project or commands its rules flag), **Ask before writes** (read-only, asks before every write), **Auto-review** (Codex's reviewer decides instead of you) and **Plan first** (Codex plans and you approve the plan on a card, [#965](https://github.com/littlebearapps/untether/issues/965)). The four app-server policies need app-server; an exec run set to one of them is refused before it starts ([#421](https://github.com/littlebearapps/untether/issues/421)). See [Codex CLI — Approval policy](interactive-approval.md#codex-cli-approval-policy). With the opt-in app-server transport (`transport = "app-server"` under `[codex]`), full auto keeps Codex's own sandbox only in projects listed as trusted in `~/.codex/config.toml`; elsewhere the run is read-only and the progress message says why, because a writable sandbox would make Codex trust the project for future chats too.
- **Approval mode** — Gemini CLI only (deprecated). Toggle between "read-only", "edit files" (file reads/writes OK, shell commands blocked via `--approval-mode auto_edit`), and "full access" (all tools approved via `--approval-mode yolo`). This is a pre-run policy. Despite its label, "read-only" (also what an unset chat shows) runs Gemini with `--approval-mode yolo`, i.e. full access — see [Interactive approval](interactive-approval.md#gemini-cli-approval-mode).
- **Ask mode** — Claude Code, Antigravity CLI once [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) is installed on the host ([#980](https://github.com/littlebearapps/untether/issues/980)), and Codex CLI on the app-server transport, labelled **Questions (plan mode only)** because Codex asks only in Plan first ([#965](https://github.com/littlebearapps/untether/issues/965)). Hidden for other engines.
- **Diff preview** — Claude Code, Codex CLI on the app-server transport (its approval cards show the diff; off shows file names only, [#963](https://github.com/littlebearapps/untether/issues/963)), and Antigravity CLI once [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) is installed on the host ([#1090](https://github.com/littlebearapps/untether/issues/1090)), where it only changes [Ask me](interactive-approval.md#antigravity-ask-me)'s approval cards. Hidden for other engines.
- **🔐 Telegram approvals** — Antigravity CLI only, from the home page or Permission mode: whether Untether's agy plugin is installed and loaded for the chat's project, the host commands to install or remove it, and a **Re-check** button. Read-only: the plugin is installed on the host, never from Telegram.
- **Follow-up** — Claude Code, Codex CLI on the app-server transport ([#1730](https://github.com/littlebearapps/untether/issues/1730)), and Antigravity CLI with Untether's agy plugin ([#775](https://github.com/littlebearapps/untether/issues/775), [#981](https://github.com/littlebearapps/untether/issues/981)). `queue` (default) or `steer` for messages sent while a run is working; see [steer follow-ups](steer-follow-ups.md). Hidden on the home page for other engines, unless the chat has its own setting (from a bare `/steer` or `/queue`, say): then it's shown so you can clear it, and the page says that runs there always queue ([#1721](https://github.com/littlebearapps/untether/issues/1721)).
- **Reasoning** — Claude Code, Codex (the levels the chat's model lists, with Codex's own descriptions, [#846](https://github.com/littlebearapps/untether/issues/846)) Antigravity CLI (where the page is called **Effort** and shows only the levels the chat's model accepts), Pi (called **Thinking**, passed as `--thinking`) and OpenCode (a model variant, passed as `--variant`). Hidden for Gemini and Amp.
- **Web search** — Codex CLI only ([#423](https://github.com/littlebearapps/untether/issues/423)). **Codex default** leaves it to your Codex config (normally cached search from an OpenAI index, with no live browsing); **Live** lets Codex search the live web; **Off** turns off Codex's built-in web search (ChatGPT apps connected to your account can still reach the web). Works on both Codex transports. Hidden when Codex says its model provider can't search, and a managed Codex policy can rule out Live or Off. A resumed session may keep the search tool it already used.
- **Engine & model** — always visible. Engine and model are merged into a single page. Shows the current engine and model override; to set a model, use `/model set <name>`. On OpenCode, **Choose model** opens a picker: choose a provider, then a model ([#512](https://github.com/littlebearapps/untether/issues/512)). The list is what `opencode models` prints for this chat's project, kept for 5 minutes; **↻ Refresh** asks OpenCode again if the list is more than 15 seconds old. Picking a model needs a group admin, like any other change. A button from an old list (OpenCode's models changed, 15 minutes passed or Untether restarted) changes nothing. If OpenCode gives no list, use `/model set`.

When you switch engines via the Engine & model page, the home page automatically shows or hides the relevant controls.

<!-- TODO: capture screenshot: antigravity-telegram-approvals-page — /config → 🔐 Telegram approvals (Antigravity) page with the plugin installed: "Plugin: …", "Approval and question wait: 900 s", "This chat's project: ready (agy lists the hooks)", the three untether agy-gate host commands and the 🔄 Re-check / ← Back buttons -->
<!-- <img src="../assets/screenshots/antigravity-telegram-approvals-page.jpg" alt="Telegram approvals page for Antigravity showing the agy plugin installed and ready for the chat's project" width="360" loading="lazy" /> -->

!!! warning "Antigravity: after switching between Workspace / Plan first and Ask me / Full access, send `/new`"
    agy keeps a conversation on the tools it started with. A conversation that began in Workspace keeps its no-shell tools after you pick **Full access** or **Ask me**, even though the footer says `full access`; the new mode applies from the next new conversation. Switching back needs `/new` too: a conversation that began in Full access or Ask me keeps its shell, which Workspace and Plan first then block. Moving between Workspace and Plan first, or between Ask me and Full access, needs no `/new`.

## Available settings

| Setting | Options | Persisted |
|---------|---------|-----------|
| Permission mode | Claude: off, on, plan-auto, auto; Antigravity: Workspace, Full access, Ask me, Plan first | Yes (chat prefs) |
| Approval policy | full auto, safe (read-only sandbox) | Yes (chat prefs) |
| Approval mode | read-only, edit files, full access | Yes (chat prefs) |
| Ask mode | off, on | Yes (chat prefs) |
| Verbose | off, on | No (in memory, cleared on restart) |
| Diff preview | default (not set), on, off | Yes (chat prefs) |
| Engine & model | any configured engine + model | Yes (chat prefs) |
| Effort / Reasoning | Claude: low, medium, high, xhigh, max; Codex: what the model lists (low … xhigh, max, ultra, persistent); Antigravity: low … max (only those the model accepts); Pi: off … max; OpenCode: any variant name | Yes (chat prefs) |
| Web search | Codex default, Live, Off (Codex) | Yes (chat prefs) |
| Cost & usage | API cost, subscription usage, budget, stop at limit | Yes (chat prefs) |
| Resume line | off, on | Yes (chat prefs) |
| Info line | off, on | Yes (chat prefs) |
| Listen | all, mentions | Yes (chat prefs) |
| Follow-up | queue, steer | Yes (chat prefs) |
| Budget | off, on | Yes (chat prefs) |
| Stop at limit | off, on | Yes (chat prefs) |

Diff preview has three states. **default** (not set) shows the diff on the approval cards that appear but holds no edit just to preview it; **on** also makes an edit or command that reaches Untether for approval wait for your tap, with the diff; **off** shows approval buttons only. Which edits reach Untether depends on the Claude permission mode, so the page adds a note for the chat's mode and the home line says what On holds there ([#1147](https://github.com/littlebearapps/untether/issues/1147)):

| Permission mode | Home line after `on` | What On holds |
|---|---|---|
| on (plan) | `edits before plan approval wait` | an edit or command Claude tries before you approve its plan; once you approve the plan, or one held edit, the rest of that reply runs |
| plan-auto | `rarely holds: plans auto-approved` | only an edit tried before the plan is approved for you; the plan's edits run |
| auto | `only edits Claude Code asks about` | protected files, or actions after repeated classifier blocks; Claude Code approves in-project edits itself |
| dontAsk, bypassPermissions | `rarely holds in this mode` | almost nothing |
| off (acceptEdits), manual | `nothing extra in this mode` | nothing extra: Claude Code asks you itself and its cards show the diff (in off, in-project edits still run) |
| engine default, no mode in `untether.toml` | `edits sent for approval wait` | nothing: Claude Code runs without approval buttons |

With no Diff preview setting, neither On nor Off is ticked; **Clear** goes back to default ([#1115](https://github.com/littlebearapps/untether/issues/1115)).

In an Antigravity chat, Diff preview only changes [Ask me](interactive-approval.md#antigravity-ask-me)'s approval cards, so the home line reads `only in Ask me` while the chat is in Workspace, Plan first or Full access, whatever the setting. In Ask me it reads `edits ask first` (on), `buttons only` (off) or `diffs on cards` (default) ([#1167](https://github.com/littlebearapps/untether/issues/1167)).

Approval policy appears instead of Permission mode when the engine is Codex CLI. Approval mode appears instead of Permission mode when the engine is the deprecated Gemini CLI.

### Triggers page {#triggers-page}

When `[triggers]` is enabled, the home page gains a bottom row with a `⏰ Triggers` button that opens the Triggers page (`config:tg`), even when nothing is configured yet (the page then explains how to add one). When at least one cron or webhook is configured, the same row also carries the one-tap **⏸ Pause triggers** / **▶️ Resume triggers** toggle ([#296](https://github.com/littlebearapps/untether/issues/296)) ([#271](https://github.com/littlebearapps/untether/issues/271) Tier 2 + [#294](https://github.com/littlebearapps/untether/issues/294)).

The Triggers page shows:

* **State and counts** — `running` / `paused`, plus per-chat cron and webhook totals.
* **Master pause/resume toggle** — tap **Pause** to suspend all cron firing and webhook dispatch globally without editing config; tap **Resume** to clear it. While paused, webhooks return `503 triggers paused` (with `Retry-After: 60`), the webhook server's HTTP `/health` endpoint reports `paused: true`, and `/ping` shows `⏸ triggers paused: … (suspended)`. Pause is in-memory only — restart auto-resumes (the safe default).
* **Per-chat cron list** — each line shows the cron `id`, human-readable schedule via `describe_cron(schedule, timezone)`, project, engine, the cron's own `model=` / `effort=` / `mode=` when it sets one ([#743](https://github.com/littlebearapps/untether/issues/743)), its run budgets `turns=` / `budget=$` / `limit=Ns` and `quiet` when set ([#1412](https://github.com/littlebearapps/untether/issues/1412)), today's runs against its daily cap (`runs=3/10`) and its quiet hours when set ([#1568](https://github.com/littlebearapps/untether/issues/1568)), and last-fired relative time.
* **Per-chat webhook list** — each line shows the webhook `id`, path, auth scheme, project, engine, the webhook's own `model=` / `effort=` / `mode=` when it sets one ([#1122](https://github.com/littlebearapps/untether/issues/1122)), its run budgets, `quiet`, daily cap and quiet hours the same way, and last-fired.

Lists are scoped to the current chat (`crons_for_chat()` / `webhooks_for_chat()` with the bridge `default_chat_id` fallback), capped at 10 entries with a `…and N more (see untether.toml)` overflow marker. The pause/resume controls remain visible even when the chat has no triggers configured. `📡` is Listen only; Triggers always use `⏰`, matching `/ping` and the run footer.

See [Schedule tasks](schedule-tasks.md#pausing-all-triggers) for the pause flow end-to-end.

### Loop mode page {#loop-mode}

When the active engine is Claude Code, the home page gains a `🔁 Loop mode` button that opens the Loop sub-page ([#289](https://github.com/littlebearapps/untether/issues/289)). Loop mode is **off by default** — turning it on lets Claude schedule repeated runs: Untether declines Claude Code's own `CronCreate` and runs the schedule itself, with the `[loop]` caps, firing each iteration with `claude --resume` whether or not the session is still open ([#925](https://github.com/littlebearapps/untether/issues/925)). With it off, Claude can't schedule recurring or timed tasks and points you here, or to `/at` for a one-off. Self-paced wake-ups (`ScheduleWakeup`) work in both modes, up to `max_iterations` in a row.

The page shows:

* **State** — `Currently: On (global)` / `Off (global)` (no per-chat override, so the `[loop] enabled` default applies) or `On (per-chat)` / `Off (per-chat)`.
* **Cost + quota warning** — explicit reminder before turning ON: every loop fire counts against `[cost_budget]`, so set a budget first.
* **💰 Set a budget** — deep-link to the `Cost & Usage` page (`config:cu`) for one-tap budget setup.
* **Buttons** — `[On] [Off]` with ✓ on the active per-chat choice, then `[Clear override] [💰 Set a budget]` and `[← Back]`.

`/cancel` and `/new` both drop pending loop iterations for the current chat (or forum topic); the next message resumes the session without the cancelled loop, and new loops in that session run normally ([#926](https://github.com/littlebearapps/untether/issues/926)). `/continue` is unaffected (it doesn't trigger loop replay).

Loop mode is **Claude-only** (`LOOP_SUPPORTED_ENGINES = frozenset({"claude"})`); the button is hidden for other engines. See [Schedule tasks → Loop mode](schedule-tasks.md#loop-mode) for the full architecture and cost guidance.

### Cost & Usage page

The Cost & Usage sub-page merges cost display and budget controls into a unified page with toggle rows:

- **API cost** — per-run cost in the message footer (requires engine cost reporting)
- **Subscription usage** — 5h/weekly subscription usage in the footer (Claude Code), or the quota line built from what Untether last read (Antigravity CLI from `/usage`; Codex from `/usage`, its own updates and a background read)
- **Budget** — turn budget tracking on or off for this chat (overrides global `[cost_budget]` setting)
- **Stop at limit** — per-chat override of `[cost_budget] auto_cancel`. Stops new runs once the daily budget is reached and ends a session after the reply that passes the per-run budget. It can't interrupt a reply in progress (see [Cost budgets](cost-budgets.md#stop-at-limit))

Each toggle uses the `[✓ Label: on] [Label: off] [Clear]` compact pattern (labels distinguish the four toggles). Clear removes the per-chat override and falls back to the global config.

For historical cost data across sessions, use the [`/stats`](../reference/commands-and-directives.md) command.

### Info line page

`🏷 Info line` hides or shows the `🏷 dir: my-project @main | sonnet 4.6 · plan` line under Untether's messages ([#243](https://github.com/littlebearapps/untether/issues/243)). It applies to this chat's current engine only: a `/<engine>` message for another engine keeps that engine's own setting ([#1768](https://github.com/littlebearapps/untether/issues/1768)). Unset, it follows `[footer] show_info_line` (on by default), which covers every chat and engine. The resume line and warnings aren't affected.

With it off, a reply can't read the project or branch from an old message. If that message shows a resume line, the reply goes back to its session's project, until Untether restarts; otherwise it runs in the project the chat or topic is set to. A session that is still open keeps the old setting for answers it sends on its own (such as after a background task) until your next message. Leave it on if you switch projects inside one chat. Details: [Context resolution](../reference/context-resolution.md#context-footer-dir).

### About page

`ℹ️ About` shows the Untether version and a `py X.Y.Z · <engine> X.Y.Z · …` line with the version of each available engine CLI (in alphabetical order) that answers `--version` (Pi included), plus GitHub, bug-report and feature-request links. The engine CLIs are checked side by side in the background, so the page opens in a few seconds without holding up the bot, and the versions are reused for 5 minutes ([#951](https://github.com/littlebearapps/untether/issues/951)).

## Callbacks vs commands

- **Text command** (`/config`): sends a new message with the menu.
- **Button tap**: edits the existing message in place — no message spam.

All button interactions use early callback answering for instant feedback.

## Related

- [Plan mode](plan-mode.md) — detailed plan mode documentation
- [Interactive approval](interactive-approval.md) — approval buttons and engine-specific policies
- [Cost budgets](cost-budgets.md) — budget configuration and alerts
- [Verbose progress](verbose-progress.md) — verbose mode details and global config
- [Switch engines](switch-engines.md) — engine selection
- [Group chat](group-chat.md) — listen mode in groups
