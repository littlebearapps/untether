---
title: "Untether — Frequently Asked Questions"
description: "Common questions about Untether: installation, supported engines, costs, privacy, troubleshooting, and design choices."
---

# Frequently Asked Questions

> Quick answers to the questions users ask most often. Website: <https://untether.cc>.

## What is Untether?

Untether is a Telegram bridge for AI coding agents. It runs on your computer (or a server you control) and forwards messages between Telegram and the agent CLI of your choice — Claude Code, Codex, OpenCode, Pi or Antigravity CLI. (Gemini CLI and Amp are still included, but deprecated and no longer supported.)

Your machine still does all the work. Untether is the wire between your phone and the agent, with progress streaming, interactive approval buttons, voice transcription, cost tracking, scheduled runs, and inline settings layered on top. The intent is simple: keep using the same agent you already use, but stop being chained to a terminal window when you want to walk the dog or watch the footy.

## How do I install Untether?

Untether is published to PyPI and needs Python 3.12 or newer. With [`uv`](https://docs.astral.sh/uv/) installed:

```sh
uv tool install untether
untether
```

Or with `pipx`:

```sh
pipx install untether
untether
```

The first run launches a setup wizard that walks you through creating a Telegram bot with [BotFather](https://t.me/BotFather), picks one of three workflow modes (assistant, workspace, or handoff), connects your chat, picks a default engine from the agent CLIs it finds installed, and writes `~/.untether/untether.toml` with the bot locked to your Telegram account (`allowed_user_ids`). After the wizard finishes, send a message to your bot in Telegram and the agent runs on your machine.

Already have a bot token? Answer **yes** when the wizard asks whether you have one, paste it in, and the BotFather walkthrough is skipped. To re-run the wizard later, use `untether --onboard`. Full walkthrough: [Install and onboard](https://littlebearapps.com/help/untether/install/).

## Which AI coding agents does Untether support?

Untether supports five agent CLIs out of the box:

- **[Claude Code](https://docs.anthropic.com/en/docs/claude-code)** — complex refactors, architecture, long context, and the fullest set of interactive features: plan mode, ask mode, diff preview, the Pause & Outline plan gate and live sessions.
- **[Codex](https://github.com/openai/codex)** — fast edits, shell commands, OpenAI subscription via ChatGPT login. From v0.36.2, the opt-in app-server transport (`transport = "app-server"` under `[engines.codex]`) adds approval cards, plan mode, question buttons, `/steer` and live sessions; see [Can Untether use Codex app-server?](#can-untether-use-codex-app-server).
- **[OpenCode](https://opencode.ai)** — 75+ providers via Models.dev, local model support. Untether supports the OpenCode 1.x CLI (`npm install -g opencode-ai@1`); OpenCode 2.x (`@opencode/cli`) isn't supported yet, and Untether refuses to start a run on it and tells you how to switch back.
- **[Pi](https://github.com/earendil-works/pi/tree/main/packages/coding-agent)** — multi-provider auth, conversational style.
- **[Antigravity CLI](https://antigravity.google)** (`agy` 1.3.1 or newer) — Google's successor to Gemini CLI, supported as its own `antigravity` engine from v0.36.1: progress, resume, model and effort, a pre-run permission mode, background commands and subagents in the progress message, and quota and AI credits in `/usage`. Plan first works, and with Untether's agy plugin installed on the host (`untether agy-gate install`) **Ask me** sends Approve / Deny cards for its shell commands and other risky tools, its questions get buttons, and you can steer a running turn. It's a separate engine from the deprecated Gemini CLI, with its own sign-in and sessions. Guide: [Use Antigravity CLI](https://littlebearapps.com/help/untether/antigravity/). See [Can I use Antigravity CLI with my Google account?](#can-i-use-antigravity-cli-with-my-google-account) before you sign in.

Two further engines are still included and still load, but are **deprecated and no longer supported** — no bug fixes, no testing, and they may be removed in a future release. Don't start new work on them:

- **[Gemini CLI](https://github.com/google-gemini/gemini-cli)** — Google [retired Gemini CLI for individual accounts (free, Google AI Pro and Ultra) on 18 June 2026](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/) and replaced it with [Antigravity CLI](https://antigravity.google). Gemini CLI still works with paid Gemini API keys and Enterprise licences, and the engine still loads, but Untether no longer tests it or fixes bugs in it. Antigravity CLI is supported as its own `antigravity` engine (above).
- **[Amp](https://ampcode.com)** — Untether's Amp integration is no longer maintained. Amp remotely refuses clients it considers out of date, and Untether does not track that cadence, so a working setup can stop working without notice. This is a decision about our integration, not about Amp itself.

You can switch between engines per-message by prefixing with `/<engine>` (e.g. `/claude`, `/codex`). Each chat or topic can also have its own default engine. The full per-engine feature matrix is in the [engine compatibility reference](https://github.com/littlebearapps/untether/blob/master/docs/reference/runners/index.md#engine-compatibility).

## Can I use Antigravity CLI with my Google account?

Yes, for your own use. Google revised §6 of its [Antigravity terms](https://antigravity.google/terms) around 1 December 2026: "running the unmodified Antigravity harness through its supported interfaces", including "using the Antigravity CLI in headless mode", "is permitted". Untether runs Google's own, unmodified `agy` binary headless on your machine and never reads or reuses your Google credentials. Google's FAQ says the same about [headless mode from another harness](https://antigravity.google/docs/faq/#can-i-use-antigravity-cli-headless-mode-from-another-harness-or-share-accounts).

The terms still forbid "sharing, pooling, or reselling individual entitlements across multiple users". So don't let several people drive one person's Google sign-in, for example in a group chat where several members send Antigravity prompts. A breach can suspend your Antigravity access, with an appeal path, and Google says it has no impact on your wider Google account. Untether still shows a one-time notice in each chat on a Google sign-in. This isn't legal advice.

For a bot that several people use, pick a route that isn't one person's entitlement: set `"modelProvider": "gemini"` in agy's settings file and `GEMINI_API_KEY` in Untether's environment (billed per token by Google), or use `AGY_ADC_AUTH=true` with Google Cloud credentials. Steps are in [Switch engines](https://littlebearapps.com/help/untether/switch-engines/#antigravity-cli), and day-to-day use is in [Use Antigravity CLI](https://littlebearapps.com/help/untether/antigravity/).

## Do I need an API key to use Untether?

In most cases, no. Untether uses whatever authentication your agent CLI already has — your existing Claude Pro/Max subscription via OAuth, your ChatGPT Plus/Pro/Business plan via the Codex device-auth flow, or your OpenCode/Pi provider login. If `claude auth status` works on your machine, Untether will use the same authentication.

The two [deprecated engines](#which-ai-coding-agents-does-untether-support) are the exception: Gemini CLI no longer authenticates individual or free Google accounts at all (upstream EOL, 18 June 2026), and Amp requires a current client that Untether does not track. Both fail with an authentication or version error rather than falling back to anything — Untether never silently reroutes a run to a different provider.

API keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, etc.) are only needed if you specifically want API billing instead of a subscription, or for engines that don't offer subscription auth (e.g. some OpenCode providers). For Antigravity CLI a personal Google sign-in is fine for your own use; a bot that several people use needs a key (`GEMINI_API_KEY`) or an Enterprise sign-in — see [the question above](#can-i-use-antigravity-cli-with-my-google-account). Untether doesn't run any models itself — it spawns the agent CLI as a subprocess. For Claude it also reads your subscription quota from Anthropic using Claude Code's existing login (only for `/usage` and the opt-in quota footer), so there's nothing extra to set up.

The one exception is transcribing voice notes: Untether ships with optional Whisper-via-Groq support. That's a separate API key (`voice_transcription_api_key`) which is masked in logs as `SecretStr` and only sent to your configured transcription endpoint — as are credentials embedded in a configured URL (`https://user:pass@host/v1`), which are masked in every log line. A message you dictate and send as text needs none of this.

## Where does my code and data go?

Untether runs entirely on your machine (or your server). Your repo, your environment, your authenticated agent — Untether is just a transport.

- **Telegram** sees the messages you exchange with your bot — that's the user-content channel by design. Messages are encrypted in transit but Telegram does have access to them on its servers, so treat the bot like any other chat: don't paste production secrets into prompts.
- **Your agent CLI** sees whatever you send in the message plus your project's filesystem (subject to whatever permission controls the engine has — Claude's `--permission-mode`, Codex's sandbox (`--sandbox`), etc.). It gets only an allowlisted part of Untether's environment (OS basics, provider keys, its own settings), not every variable in it; Codex and OpenCode joined that allowlist in 0.36.2.
- **The agent's vendor** (Anthropic / OpenAI / Google / Sourcegraph / etc.) sees whatever the agent CLI sends to its API — same as if you ran the CLI directly in a terminal.
- **Untether itself** doesn't phone home, doesn't send analytics, doesn't have a remote service. Crash logs stay on your machine. The bot token, allowlisted user IDs, webhook secrets and any optional voice-transcription API key live in your local `untether.toml` (or, from 0.36.2, the bot token and webhook secrets can come from the service environment or an owner-only file instead) and are masked in operational logs. Its only outbound calls are the Telegram Bot API, Anthropic's subscription-usage endpoint (with Claude Code's own login, only when you send `/usage` or turn on the subscription-usage footer; Codex's quota is read through the Codex CLI itself), the voice-transcription endpoint you configure (for voice notes only), and any URLs your own cron or webhook triggers fetch or forward to.

If you want stricter sandboxing, run Untether inside a container or on a VM. The whole bridge is one Python process and a few state files in `~/.untether/`.

## How do I approve tool calls from my phone?

When Claude Code wants to do something that needs approval — run a shell command with `/planmode off`, say, or start on a plan in plan mode — Untether posts the request to your Telegram chat with inline buttons. A tool request gets ✅ Approve / ❌ Deny (file edits come with a diff preview); a plan gets ✅ Approve Plan / ❌ Deny / 📋 Pause & Outline Plan. Tap a button and the agent continues immediately. When Claude Code says why it's asking (a hook, a rule or the auto-mode classifier), the request shows that reason too; in auto mode it always gives one. The request its buttons answer stays on the card, however many steps come after it. A long command, diff or input is shortened, and the card says how much isn't shown. If the card runs out of room for the request itself, it says so and has no Approve button. A request waits for your answer, with reminders, for as long as the session is open (up to its 4-hour cap); it isn't denied after a few minutes. If a background agent asks after Claude has already replied, the request arrives as its own message with the same buttons. A second tap on a button that's already been answered (or on a request Claude Code has since withdrawn) only tells you so; it never sends a second answer. Buttons only work in the chat where they appear. In a group, any allowed user can answer by default; set `approval_originator_only = true` under `[transports.telegram]` so only the person who started the run can. Scheduled crons and webhooks can't wait for a tap, so anything they would ask about is denied straight away and listed in the run's final message — give every Claude cron that should act on its own an explicit `permission_mode` (see [Schedule tasks](https://littlebearapps.com/help/untether/schedule-tasks/)).

If you click "Pause & Outline Plan", Claude writes a plain-language summary of what it's about to do, and you get a second round of buttons: ✅ Approve Plan / ❌ Deny / 💬 Let's discuss. Approving here starts the work straight away. You get the same full card without asking when a plan is from an earlier session, or when something other than Claude changed the plan file (you, a sync tool, a formatter hook): then the plan first goes back to Claude, so you never approve a text you haven't seen. An approval covers that reply only: your next message, and any background wake-up in plan mode, starts in plan mode again — once any background agents that reply started have finished their work (until then, replies say `⚠️ Not re-planned`).

Per-chat permission mode (`/planmode on/plan-auto/auto/off`, or `/config → Permission mode`) controls when the buttons appear. A fresh install sets none: until you pick a mode (or set `[engines.claude] permission_mode` in `untether.toml`), Claude Code runs under its own settings with no buttons, and `/planmode show` says **engine default**.

- **on** — Claude plans without editing files, and you approve the plan before changes start.
- **plan-auto** — plan mode, with the plan transition approved for you, so no buttons appear. The exception is a plan file that another program changed, or an older one that Untether doesn't know: then you get the card, and so does every plan after it until you approve one.
- **auto** — Claude Code's own auto mode: a classifier approves routine work and blocks risky actions such as sending sensitive data to external endpoints. Questions the agent asks you still come through as buttons. Auto mode needs a model and account that support it: where it isn't available (a model without it, a gateway, or auto mode turned off in Claude Code's settings), Claude Code quietly runs in its ordinary ask-first mode instead, so Untether shows a `⚠️ Asked for auto mode — Claude Code is running default` line in the run and sends permission requests, shell commands and file edits included, to Telegram for approval instead of approving them. In auto, the default tool allowlist pre-approves only reads, so nothing else runs unchecked when that happens ([#1577](https://github.com/littlebearapps/untether/issues/1577)).
- **off** — no plan phase; file edits and common filesystem commands run without asking, and other actions (most shell commands, web fetches, MCP tools) ask for approval unless your Claude Code settings allow them.

In the plan, plan-auto and auto modes (and `bypassPermissions`) you'll still see an Approve/Deny card when Claude Code itself asks first: an edit before the plan is approved, one of your `permissions.ask` rules, a risky `rm`, or auto mode handing back an action it blocked. A few actions need you at the session; Untether denies those and shows the `claude --resume` line so you can finish them in a terminal.

The **plan-auto** mode was called `auto` before v0.36.0. It was renamed because Claude Code introduced its own `auto` mode, and the two names collided. If you set `permission_mode = "auto"` in `untether.toml` and want the old behaviour, change it to `"plan-auto"`. Untether logs one warning at startup (and again if a config reload changes the list) naming every engine setting and cron that uses `"auto"`. Per-chat settings you made through the buttons are migrated for you.

For non-Claude engines, approval is mostly enforced per-engine pre-run — Codex runs inside its sandbox (`/config` → Approval policy: **safe** = read-only; with `transport = "app-server"` under `[engines.codex]`, **Ask me** and **Ask before writes** send Approve / Deny cards, with a diff for file changes, whenever Codex needs more than its sandbox allows, **Auto-review** lets Codex's own reviewer decide, and **Plan first** posts Codex's plan with an **Approve Plan** card), Antigravity CLI uses a permission mode (`/config` → Permission mode: **Workspace** by default, which reads and edits files in the project and has no shell, web or MCP tools; **Plan first**, which writes a plan and waits for you to tap **Approve Plan**, **Deny** or **Let's discuss** before anything changes; **Ask me**, which needs Untether's agy plugin (`untether agy-gate install`) and sends an Approve / Deny card with a command or diff preview for every shell command, web fetch, MCP or browser tool, timer, subagent, protected config file or file outside the project, while reads and ordinary in-project edits run on their own (they ask too, with the diff, when `/config` → **Diff preview** is on); or **Full access**), the deprecated Gemini CLI uses `--approval-mode` — rather than via mid-run buttons (Antigravity's Plan first and Ask me cards, and Codex's app-server cards, are the exceptions). With the agy plugin installed, a question Antigravity asks gets option buttons in any mode, and `/steer` reaches a running Antigravity turn. Ask me is refused in a project where agy loads its own hooks, plugins, agents or MCP servers that Untether doesn't manage; from v0.36.2, if you set them up yourself, a chat admin can tap **🔓 Trust current config…** on the refusal, check the list and confirm, and Ask me then runs there until that config or agy's version changes (scheduled runs never use it; revoke in `/config` → 🔐 Telegram approvals). Full guide: [Interactive approval](https://littlebearapps.com/help/untether/interactive-approval/).

## Who can change settings in a group chat?

Only a group admin or the group's creator. In a group, anyone allowed to use the bot can send prompts, open `/config`, move between its pages and read the current values, but changing a setting needs an admin: every button in the `/config` menu that changes something (permission mode, engine, model, effort, listen mode, follow-up mode, verbose, budget and **Stop at limit**, loop mode, **Pause triggers**), and the commands `/planmode`, `/verbose`, `/model set`, `/reasoning set`, `/agent set`, `/listen`, `/ctx set` / `/ctx clear`, `/topic` and bare `/steer` / `/queue` (`/ctx` and `/topic` from v0.36.3, [#1588](https://github.com/littlebearapps/untether/issues/1588)). Anyone else gets `changing settings is restricted to group admins.` and nothing changes. `/planmode show` stays open to everyone, and private chats have no such restriction. `/auth codex` works only in a private chat with the bot, because it posts a sign-in code that anyone who reads it could redeem ([#1582](https://github.com/littlebearapps/untether/issues/1582)). If Codex is already signed in, it asks you to send `/auth codex confirm` first, since starting the flow signs the whole host out of Codex until it ends ([#1655](https://github.com/littlebearapps/untether/issues/1655)). Replying to someone else's message never changes the project or session your prompt runs in; only a reply to the bot's own message does ([#1583](https://github.com/littlebearapps/untether/issues/1583)).

For a shared bot you can also name host operators and approvers: `admin_user_ids` limits `/restart`, `/auth codex` and pausing every trigger to the users you list, in any chat, and `approver_user_ids` limits who can answer approval buttons and questions, including on scheduled runs. Both are empty by default, which keeps the behaviour described here ([#1589](https://github.com/littlebearapps/untether/issues/1589), [#1133](https://github.com/littlebearapps/untether/issues/1133)).

The menu and `/planmode` / `/verbose` have required an admin since v0.36.1; before that only the other commands did. If Untether can't confirm your role with Telegram, it refuses the change rather than letting it through. An admin who posts anonymously should tap the menu buttons instead of typing an action, because Telegram only reports the real account for a button tap. Full guide: [Group chat](https://littlebearapps.com/help/untether/group-chat/#admin-only-commands).

## Can I carry on a terminal session from Telegram?

Yes. Send `/continue` (optionally followed by a prompt) and Untether picks up the most recent session the engine CLI ran in that project's directory, including one you started in a terminal. It works with Claude Code, Codex, OpenCode, Pi and Antigravity CLI. To resume a particular session instead, reply to the message that carries its resume line.

For Antigravity, `/continue` resumes only the conversation agy last ran from the project's own directory, and replies `No Antigravity conversation for this project yet` when there is none; it never picks up a conversation from a parent or child folder. On every engine, a `/continue` that fails leaves the chat's own saved session alone, and one sent while a run is still active in that session is refused until the run is done. If that run was itself started with `/continue`, yours waits its turn instead. Full guide: [Cross-environment resume](https://littlebearapps.com/help/untether/cross-environment-resume/).

## Why can't Antigravity run shell commands after I switched to Full access?

**Send `/new`.** Antigravity (`agy`) keeps a conversation on the tools it started with. A conversation that began in **Workspace** mode keeps its no-shell tools after you switch the chat to **Full access**, even though the footer says `full access`. Full access takes effect from the next new conversation, so send `/new` and then your message. The `/config` toast says the same: `Permission mode: full access — send /new if you're switching from Workspace or Plan first (not from Ask me)`. The same goes for a switch to **Ask me**: a conversation that began in Workspace has no shell to ask you about until you send `/new`.

In Workspace, Antigravity can read, create and edit files in the project but has no shell, web or MCP tools. Ask for a shell command and it tells you that needs Full access; the command doesn't run. It also can't delete or rename files, so a "rename" is a copy and the original stays. Switching from Full access back to Workspace needs `/new` too: a conversation that began in Full access keeps its shell tool, so Workspace blocks it and the turn ends on a ⚠️ notice asking for `/new`. Full guide: [Interactive approval](https://littlebearapps.com/help/untether/interactive-approval/#antigravity-cli--permission-mode).

## What happens if my agent crashes or my phone loses signal mid-run?

Untether is built around the assumption that your phone is unreliable but your computer isn't. Two things matter here:

1. **Your agent keeps running.** It's a subprocess on your machine. It doesn't care whether your phone is connected, whether Telegram is open, or whether you've gone to sleep. Progress messages buffer locally; reconnection rendering is automatic.
2. **Untether catches the common failure modes.** If a Claude Code session exits prematurely after a tool result without processing it (a known upstream bug), Untether auto-resumes it. If a resume comes back empty — 0 turns and no answer, another upstream turn-state bug — Untether quarantines that session and automatically retries your message on a fresh one, telling you it did so. When Claude hands work to a background task or subagent and ends its turn, Untether keeps the session open (in any chat with a permission mode set through `/planmode`, `/config` or `[engines.claude] permission_mode` — the same control channel the approval buttons use): the task's result comes back as a new `🔔 Background task finished` message, and anything you send meanwhile goes into that same session rather than a new one. While tasks run, a `⏳ background (N)` block and a status message show each one's elapsed time and progress. A session waits up to 30 minutes after the last sign of background activity (the 30 minutes restart whenever an agent makes progress), or longer when Claude gave a background command a longer timeout (up to 2 hours) or scheduled a wake-up (up to 1 hour), with a 4-hour cap per session (`[watchdog] live_session_max_s`, adjustable up to 24 hours). If you `/cancel` or Untether restarts while background tasks are running, it stops them cleanly and tells you which ones, and a closing line says whether your next message continues the same session. If something outside Untether kills an open session (the OOM killer, a `kill`, a crash between turns), you get one `⚠️ The Claude session ended unexpectedly` notice naming any background tasks that were stopped. If the bot is restarted while a run is in progress, ephemeral approval messages are cleaned up and orphaned progress messages get a `⚠️ Interrupted by an Untether restart` marker. Stalls that look "alive but silent" trigger progressive warnings, and the watchdog auto-cancels truly dead processes. If a saved session can't be resumed at all (it no longer exists), Untether clears it and the error says so (`ℹ️ The saved session couldn't be resumed, so it was cleared`); a Codex, OpenCode or Pi run that fails for some other reason, such as a bad model name, keeps the session so you can fix the cause and carry on.

Everything important — Telegram update offsets, active progress message references, trigger fire history — is persisted to disk so a restart picks up where you left off without dropping or duplicating messages.

## Why did my background Codex plugin job stop when another chat finished?

If you use OpenAI's Codex plugin for Claude Code (`/codex:*`) with `--background`, the plugin runs one Codex helper per git repository, shared by every Claude session working in that repo. When any of those sessions ends, the plugin shuts the helper down and every other session's running Codex job stops with it. The job's status can then read `running` indefinitely. This is a bug in the plugin, not in Untether (tracked upstream in [openai/codex-plugin-cc#671](https://github.com/openai/codex-plugin-cc/issues/671)), and it also hits terminal users. It shows up more under Untether because each chat, cron and webhook that works in the same repo is its own Claude session, and an idle chat's session closes on its own. Untether keeps a chat's session open while that chat's own plugin job runs, but it can't stop another session in the repo from ending. Until the plugin is fixed, give each project its own git repo, keep plugin jobs in the foreground (or wait for them in the same turn), and for long jobs run `codex exec` directly instead, for example in a detached `tmux` session that writes its answer to a file. See [#1253](https://github.com/littlebearapps/untether/issues/1253).

## Can I change Claude's instructions while it's still working?

Yes, with Claude Code, with Codex on the app-server transport (from v0.36.2), and with Antigravity when Untether's agy plugin is installed (`untether agy-gate install`). By default a message you send while a run is working is queued: it runs as the next turn once the current one finishes. Send `/steer <text>` instead and the message goes straight into the running turn. Claude reads it the next time a tool finishes and folds it into the answer it's already writing. You get a `↪️ Steered into the current run.` reply, and the progress message shows when Claude has picked it up. To make steer the default for a chat, send `/steer` on its own or use `/config` → Follow-up. `/queue` switches back, and `/queue <text>` queues a single message. For Claude, steering needs a permission mode (`/planmode`) so the session stays live; Codex takes the message into its running turn with its own steer request (Codex on the default `exec` transport can't, so it queues); for Antigravity, it reaches the agy run that is working, before its next step. If you changed the mode, model or project after the run started, the message queues and starts with the new settings. Files, forwards, OpenCode and Pi always queue, and Untether tells you when a steer couldn't be delivered. Editing a message after you've sent it doesn't change what runs: cancel the queued one and send it again. Full guide: [Steer follow-ups](https://littlebearapps.com/help/untether/steer-follow-ups/).

## Why does Claude say its safeguards stopped a response?

Anthropic runs real-time safeguards on Claude's responses. When one flags a request (most often in security-related work), the response is stopped and Claude Code reacts in one of three ways: it retries once on the same model, it switches to a fallback model, or it ends the turn without an answer. Untether shows which one happened. The progress message gets a `🛡️ <model> safeguards stopped a response` line with the outcome (`retried once`, `switched to <model>`, or `not retried`), and the final reply gets a matching `🛡️ safeguards stopped …` footer line. A safeguard stop is never reported as an error, and if the turn ended with no answer Untether says so rather than sending an empty message.

The first time it happens in a session, the footer also carries a pointer to Anthropic's guidance. For cyber-security work that's the [real-time cyber safeguards article](https://support.claude.com/en/articles/14604842-real-time-cyber-safeguards-on-claude), which covers the Cyber Verification Program; otherwise it's Claude Code's [automatic model fallback](https://code.claude.com/docs/en/model-config#automatic-model-fallback) docs, which explain which model it switches to and the `switchModelsOnFlag` setting. If a request keeps getting stopped, rephrase it or pick a different model with `/model`. Untether doesn't bypass or retry around safeguards itself; it only makes the stop visible.

## How can I tell when Claude's context is filling up?

Look at the end of the status line, the first line of every progress message and reply: `done · claude · 1m 36s · step 10 · 62% ctx` means the conversation fills 62% of Claude's context window. The value updates as Claude works and is shown on follow-up turns too. For current Claude models it appears from the first step, even straight after a restart; for a model Untether doesn't know yet it appears once that model's first reply has finished, and Untether then remembers the size in `context_windows.json` next to your config. It reads a little lower than `/context` in the terminal while Claude is in the middle of tool calls, because Untether only sees the usage of Claude's last response. When Claude compacts the conversation, automatically as the window fills or because you sent `/compact` as a follow-up while the session is still live, the progress message shows a `🗜️ Compacting context…` row that becomes `🗜️ Context compacted · 182k → 41k tokens (auto)`. The value then disappears until Claude's next response, and comes back lower, followed by how many times the session has been compacted: `18% ctx (1)`, then `41% ctx (2)` (just `🗜️ 1` while there is no percentage). The count stays with the session across follow-ups, resumes and restarts, and starts again after `/new`. A long compaction isn't treated as a stall. Antigravity chats show an estimate instead, written `~3% ctx`: the tokens the model last read against the context window Google publishes for that model. It appears only when the chat has a model set (`/model set`) that Untether has a published figure for, and agy compacts on its own schedule, so a low figure doesn't mean compaction is far off (a `/compact` you send in an Antigravity chat runs agy's own compaction and is confirmed as `🗜️ Context compacted (manual)`, with no token figure, on agy 1.5.18 and older; agy 1.5.25 and later don't offer `/compact` to Untether, so it replies `Compaction isn't available` and you can run `/compact` in agy's own terminal instead). Antigravity's compactions, its own and yours, are counted in brackets the same way: `~5% ctx (1)`. Codex chats on the app-server transport (below) show Codex's own figure, written `62% ctx`, a `🗜️ Compacting context…` row when Codex compacts, and the same compaction count (a `/compact` you send there runs Codex's own compaction and is confirmed as `🗜️ Context compacted (manual)`); Pi chats show the count on its own (`🗜️ 1`), because Pi reports no percentage; Codex on the default transport and the other engines don't show either yet. To hide it, set `show_context_usage = false` under `[progress]` in `untether.toml`; the change applies to the next message without a restart. See [Verbose progress](https://littlebearapps.com/help/untether/verbose-progress/#read-the-status-line).

## Can Untether use Codex app-server?

Yes, as an opt-in from v0.36.2. By default Untether runs `codex exec` for each message. Add `transport = "app-server"` under `[codex]` in `untether.toml` and Untether talks to a private `codex app-server` instead, using the same ChatGPT login. You get the same progress rows and replies, plus Codex's own context figure in the status line (`62% ctx`), a `🗜️` row when Codex compacts, `/compact` running Codex's own compaction, `/steer` into a running turn, and a cleaner `/cancel` (Codex stops the turn itself). After an answer the Codex process stays open for about a minute, so a follow-up goes straight into the same session instead of starting Codex again; it closes by itself when idle, on `/cancel` or `/new`, or when you change the chat's model or mode, and your next message picks the conversation up again. If Codex stops unexpectedly between messages you get one `⚠️ The Codex session ended unexpectedly` notice. Scheduled (cron and webhook) runs never stay open. Resume lines work on both transports, so you can switch back by removing the key. Two things differ: `profile` isn't supported there, and in a project Codex doesn't trust (the folder, or its git repo root, needs its own `trust_level = "trusted"` entry in `~/.codex/config.toml`; a parent folder's entry doesn't count, so a repo nested inside a trusted folder isn't trusted), Full auto, Ask me and Auto-review run read-only and say why, because Codex would otherwise trust the project for every future chat. Approval buttons, steer, open sessions and plan mode (`/planmode on`, or `/config` → Approval policy → Plan first) are there from v0.36.2: in plan mode Codex's plan arrives with **Approve Plan**, **Deny** and **Keep planning** buttons, and questions it asks while planning come as option buttons. Plan mode works on app-server only, not on `codex exec`. If your Codex CLI is too old for the protocol Untether needs, the run is refused with a message that names the fix. See the [Codex runner reference](https://github.com/littlebearapps/untether/blob/master/docs/reference/runners/codex/runner.md#transports).

## How do I keep agents from spending too much money?

Untether ships per-run and per-day cost budgets. In `untether.toml`:

```toml
[cost_budget]
enabled = true
max_cost_per_run = 2.00      # USD; alert when a single run reaches this
max_cost_per_day = 10.00     # USD; ditto across a calendar day
warn_at_pct = 80             # warn when this % of budget is consumed
warn_run_above_usd = 20.00   # USD; alert on any single expensive run — works even without a budget
auto_cancel = false          # true = "Stop at limit": refuse new runs once the daily budget is reached
```

Budgets alert by default. Turn on **Stop at limit** (`auto_cancel = true`, or `/config → 💰 Cost & usage`) and, once today's total reaches `max_cost_per_day`, new runs are refused until local midnight: chats get a `🛑 Daily budget reached` notice with a one-shot **Run anyway** button, and crons and webhooks are skipped with a notice. A live Claude session also ends after the reply that passes `max_cost_per_run`, so background wake-ups and queued follow-ups add no more spend. Today's total is saved to disk, so a restart doesn't reset it to $0.

If you set no budget at all, Untether still flags a single run that costs more than `warn_run_above_usd` (default US$20) with a chat line and a `cost.run_outlier` log entry, so a costly session can't pass silently. When background agents were working since the previous reply, the line says so (`— includes spend by N background agents since the previous reply`), because their spend lands on whichever reply comes next. Set `notify_run_outlier = false` to keep the log entry without the chat line.

`/usage` shows your Claude subscription quota; in an Antigravity chat it shows agy's quota groups, your remaining AI credits and the last session's tokens (and with **Subscription usage** switched on in `/config` → Cost & usage, a quota line follows each answer, taken from your last `/usage`); in a Codex chat it shows your ChatGPT plan quota as Codex reports it (each usage window with its reset time, credits and the number of free resets you hold), read from Codex itself at no token cost on either Codex transport, then the last session's tokens; in OpenCode chats it shows the token totals of the chat's last session. Antigravity reports tokens but no dollar cost, so cost budgets never trip for it. `/usage debug` shows OAuth token expiry, schema-mismatch counters, and cache freshness — useful when the subscription footer goes silent. `/stats` reports per-engine totals across today, this week, and all time.

Cost tracking is most accurate for Claude (full USD reporting via API metadata) and OpenCode. For Claude, the figure on each reply is what the session spent since the previous reply — Claude reports a running total for the whole session, so Untether records the difference (resumed sessions are no longer counted twice). That includes any background agents' spend since the previous reply, and the cost line then says so (`· incl. N bg agents`). Codex reports tokens only — as a running total for the whole thread, so Untether records each run's difference (resumed runs aren't counted twice). Pi and Antigravity (and the deprecated Gemini CLI and Amp) report tokens only. Claude Pro/Max subscribers can also show their subscription quota in the footer (`⚡ 5h: 45% | 7d: 30%`, with reset times once a window passes 50%), toggled in `/config → 💰 Cost & usage`; even with it off, a warning line appears as the 5-hour window fills. Antigravity and Codex have their own optional quota lines (Codex shows `⚡ 7d: 8%`, and a warning past 70% even with the switch off); OpenCode and Pi have no subscription indicator. Codex reports no dollar cost on ChatGPT plans, so cost budgets never trip for it. See the [cost-budgets guide](https://littlebearapps.com/help/untether/cost-budgets/) for tuning.

## Does /loop work via Untether?

Yes, with **Loop mode** on (`/config → 🔁 Loop mode`). Untether then runs Claude's `/loop` schedules itself: it declines Claude Code's own scheduled task and fires each iteration when due with `claude --resume`, capped by `[loop]` `max_iterations`, `max_total_duration_hours` and `expiry_days`. A loop never runs uncapped inside an open session, and never comes back when the session is resumed. When a loop ends at one of those caps, Untether says so in the chat (`⏰ Loop finished — it reached its limit of 20 runs. Send /loop again to start another.`).

With Loop mode off (the default), Claude can't create recurring or timed tasks: it tells you scheduling is off and points you to Loop mode, or to `/at <delay> <prompt>` for a one-off. In v0.35.4 and earlier, such a task kept firing while the session was open and came back each time you resumed it. Self-paced waits (`ScheduleWakeup`, a dynamic `/loop`) still work in both modes: Untether keeps the session open after its reply while a wake-up is pending (ScheduleWakeup's own limit is one hour), and each one arrives as a `⏰ Scheduled wake-up` message. A chain of them stops after `max_iterations` wake-ups.

`/cancel` (or `/new`) stops a loop for good: the next message resumes the session without the cancelled loop coming back. With Loop mode off there is nothing to stop beyond a pending self-paced wait, which `/cancel` and `/new` also end.

Be aware: autonomous loops consume API credits or your subscription quota. Set a budget in `/config → 💰 Cost & usage` *before* turning Loop mode on: loop fires count toward the same per-run and daily budgets. Budgets alert by default; turn on **Stop at limit** (`auto_cancel = true`) and loop fires are refused once the daily budget is reached. Otherwise the runaway caps in `[loop]` are what actually bound a loop. See the [Schedule tasks how-to](https://littlebearapps.com/help/untether/schedule-tasks/#loop-mode) for details.

## Can I schedule runs or trigger them from a webhook?

Yes, in three ways, and none needs a restart:

- **`/at 30m <prompt>`** — a one-shot delay (60 seconds to 24 hours) set from the chat; `/cancel` drops it.
- **Cron triggers** — `[[triggers.crons]]` entries in `untether.toml` with a cron expression, an optional `timezone`, and `run_once = true` for a job that should fire only once.
- **Webhooks** — `[[triggers.webhooks]]` start a run from an authenticated HTTP POST (GitHub, CI or any other service), and can also write the payload to disk or forward it.

Trigger-started runs show where they came from in the footer (`⏰ cron:<id>`, `⚡ webhook:<id>`), `/ping` summarises each chat's triggers, and `/config → ⏰ Triggers` lists them with a master pause/resume toggle. A cron or webhook that names a `project` but no `engine` runs on that project's default engine. If one cron or webhook entry in `untether.toml` is invalid, only that one is skipped and Telegram tells you which; the rest keep running.

Give every Claude cron that should act on its own an explicit `permission_mode`. Nobody is there to tap a button when a cron or webhook fires, so Untether denies anything the run would have asked about — a plan approval, a question, or a tool its mode asks about — and lists the denials in the run's final message. Without a `permission_mode` the cron takes the chat's `/planmode`, then `[engines.claude] permission_mode`; if that's `plan` or a mode that asks, the run ends with a plan or a report instead of doing the work. For unattended crons set `permission_mode = "plan-auto"`, `"auto"` or `"bypassPermissions"` on the cron itself; a webhook can set its own `permission_mode` too (from v0.36.2), and one without follows the chat's mode, except that a Claude webhook never inherits `bypassPermissions` (its prompt comes from the request it receives, so it runs in `default` and anything that would ask is denied). Antigravity crons never take Full access or Ask me from the chat: they run as Workspace unless the cron itself sets `permission_mode = "full"` (or `"ask"`, which denies anything that would need a tap), a webhook gets Full access only from its own `permission_mode` plus `allow_unsafe_permission_mode = true`, and a run in Plan first only posts its plan. Untether logs `trigger.unattended_approval_risk` (and the startup message lists such crons), and every denial logs `permission.unattended_deny`. From v0.36.2, set `webhook_defaults = "strict"` under `[triggers]` to give webhooks safe defaults: a webhook without its own `permission_mode` runs in the engine's asking mode with no tools pre-approved, and one without a project or with a short secret is skipped (`strict` becomes the default in v0.37.0). `/at` runs aren't affected: their buttons work as usual. From v0.36.3 a cron or webhook run can't schedule a loop, even with Loop mode on, because the loop's later runs would happen without the trigger's limits. If Telegram is briefly unreachable when a trigger fires, Untether retries the announcement before giving up instead of silently skipping the run. Full guides: [Schedule tasks](https://littlebearapps.com/help/untether/schedule-tasks/) and [Webhooks and cron](https://littlebearapps.com/help/untether/webhooks-and-cron/).

## Can a scheduled run use a cheaper model than the chat?

Yes. Add `model = "sonnet"` (and optionally `reasoning = "low"`) to the `[[triggers.crons]]` entry, with `engine` set so the name matches. The cron's run uses that model and effort while the chat keeps its own `/model` for everything you send; a reply to the cron's message goes back to the chat's model. From v0.36.2, a `[[triggers.webhooks]]` entry takes the same `model`, `reasoning`, `permission_mode` and `allowed_tools` keys. A cron or webhook can also set its own `env` (a few literal environment variables) and, for Claude, an `agent` (`--agent`) for its runs only. To keep unattended runs in check, `max_elapsed_s` stops a run after a set time on any engine, `max_turns` and `max_budget_usd` cap a Claude run's turns and spend, and `quiet_unless_output = true` lets a watch-style cron end silently when its answer starts with `[quiet]`. Every cron and webhook run is also logged as one JSON line in `triggers_runs.jsonl` next to `untether.toml`, with its outcome, cost and any rate-limit waits. Details: [Schedule tasks — Pick a model per cron](https://littlebearapps.com/help/untether/schedule-tasks/#pick-a-model-per-cron).

## Can I send voice notes instead of typing?

Yes: you can dictate a message in Telegram and send it as text, which needs no extra service or API key, or send a voice note, which Untether transcribes through a service you set up.

Only the audio of a voice note reaches Untether, even if the app shows the words while you record. How to send the words instead: [Voice notes](https://littlebearapps.com/help/untether/voice-notes/). Android and Telegram Desktop have dictation too.

For voice notes, Untether uses a Whisper-compatible endpoint and runs the transcribed text as a normal prompt. Configure it in `untether.toml`:

```toml
[transports.telegram]
voice_transcription = true
voice_transcription_model = "whisper-large-v3-turbo"
voice_transcription_base_url = "https://api.groq.com/openai/v1"
voice_transcription_api_key = "gsk_..."   # SecretStr — masked in logs
voice_transcription_language = "en"       # optional ISO-639-1 hint
voice_transcription_prompt = "Trello, Untether, Claude Code"  # optional vocabulary bias
```

Groq's Whisper Large v3 Turbo is fast and cheap; any OpenAI-compatible Whisper endpoint works (including a self-hosted one). If you only ever speak one language, set `voice_transcription_language` (e.g. `"en"`) — without the hint, Whisper-family models occasionally guess the wrong language on very short voice notes. Untether already biases the decoder toward the terms every user speaks — Claude (as a bare name and as Claude Code), Codex, OpenCode, the agent context files (`CLAUDE.md`, `AGENTS.md`), plus Untether's own vocabulary — and it rewrites the misspellings Whisper still produces for the name ("Clawde", "Clawed Code", "Claw.md") to `Claude`, `Claude Code` and `CLAUDE.md` before the run starts. If transcription keeps mangling *your* project or tool names ("trollo" instead of Trello), set `voice_transcription_prompt` to a short comma-separated list of those names; your value replaces the built-in list, so include the engine names you care about too. Keep your list under about 500 characters (Untether rejects anything over 1000). Whisper's prompt window is ~224 tokens, and with OpenAI Whisper anything before the last 224 tokens is dropped. Keep it to genuinely high-frequency nouns, as the effect varies by model and an overstuffed prompt can make the model hallucinate those terms on short or silent clips. Set it to `""` to switch the bias off entirely. The API key is `SecretStr`-masked in `repr()` / `str()` / structlog so it never lands in journal or crash output. For safety, `voice_transcription_base_url` is SSRF-checked — a URL that resolves to a private/reserved address (e.g. a self-hosted Whisper on `localhost`, `10.x` or `192.168.x`) is rejected unless you explicitly allow its range with `voice_transcription_url_allowlist = ["10.0.0.0/8"]`. If a voice note is refused, Untether's reply names the blocked host and the exact allowlist entry to add, and the same warning appears in the log at startup. Full setup: [Voice notes](https://littlebearapps.com/help/untether/voice-notes/).

## Can agents send files back to me automatically?

Yes — agents can write files to their run's own folder inside `.untether-outbox/` (the preamble names it, for example `.untether-outbox/run-3f9a2b1c4d5e/`) during a run, and Untether delivers them as Telegram documents when the run finishes. No special tool call needed; just write to that folder and Untether picks them up on completion. Each run has its own folder, so two chats working on the same project never get each other's files; a resumed session is told its new folder. Files written straight into `.untether-outbox/` aren't sent but are counted in the run's notice, and a run whose preamble is off delivers the flat outbox as before. Run folders untouched for a week are removed. Each delivered file gets a `📎` caption, the outbox is cleaned up after delivery, and items that can't be sent (matching a deny-glob, oversized, or unsupported entry types like sub-directories) are surfaced in the final message with a `📎 Outbox skipped:` block so nothing is silently dropped. Only files written or copied into the run's folder during that run are sent, so nothing left over from an earlier session is attached to an unrelated answer.

Configure in `untether.toml`:

```toml
[transports.telegram.files]
outbox_enabled = true
outbox_dir = ".untether-outbox"
outbox_max_files = 20   # the per-file cap is fixed at 50 MB
outbox_cleanup = true
outbox_notify_skipped = true
```

The deny-globs and per-file size cap are enforced before any send, so a misbehaving agent can't exfiltrate arbitrary paths or DOS your Telegram chat with huge attachments. Sub-directories are handled two ways: by default they're archived to the run folder's `.skipped/` and listed as skipped, or set `outbox_deliver_directories = "zip"` (v0.35.4) to have each one bundled into a single `<name>.zip` document and delivered — recursive deny-globs, symlink pruning, and size caps still apply. All engines support it. Full setup: [File transfer](https://littlebearapps.com/help/untether/file-transfer/).

## Do I need to restart Untether after editing `untether.toml`?

Usually not. With `watch_config = true` at the top of `untether.toml` (it's off unless you set it), almost everything hot-reloads within a couple of seconds of saving the file. Untether watches the config file and re-applies changes in-place: cron and webhook triggers, voice-transcription settings, the allowed-user list, message timing, the file-transfer + outbox config (every `outbox_*` key is read again for each delivery; only turning `files.enabled` on for the first time needs a restart), the `show_resume_line` toggle, and every per-engine override. Per-run settings such as `[progress]`, `[watchdog]`, `[footer]` and `[cost_budget]` are re-read on every run anyway, so edits to those apply to the next run even without `watch_config`.

The exceptions are a handful of restart-only keys that affect process bring-up: `bot_token`, `chat_id`, `session_mode`, `topics`, and `message_overflow` (plus turning on `[triggers] enabled`). If you edit one of those, Untether logs a `restart_required=true` warning, sends a restart notice to your project chats and admin DMs, and you'll need to restart Untether to apply the change. (An edit that hot-reloads is confirmed with a quieter "No restart needed" note, sent only to the admin DMs and to chats with a run in progress.) The notice names the exact command for your instance — for example `systemctl --user restart untether-dev` for a second instance, or `launchctl kickstart -k gui/<uid>/<label>` on macOS. When Untether can't tell which service runs it, the notice says so in general terms; sending `/restart` from Telegram also works whenever a service manager (systemd, launchd) keeps Untether running.

**For agents:** after editing `untether.toml`, **do NOT run `systemctl restart untether` from inside an active agent session**. With `watch_config = true`, Untether has already hot-reloaded the change; the restart is unnecessary and the graceful drain will time out (120s) trying to wait for your own session to finish, which silently drops your final answer message to the user. The reload-applied notification that arrives in the chat after your edit is your confirmation it took effect.

## How do I update Untether?

If you installed with `uv`:

```sh
uv tool upgrade untether
```

If you installed with `pipx`:

```sh
pipx upgrade untether
```

Then restart the running bot to pick up the new wheel. If you're running interactively, send `/restart` from Telegram — it drains active runs first, then exits, and your launcher restarts the process. If you're running under systemd:

```sh
systemctl --user restart untether
```

Untether follows semver: patch versions (e.g. `0.35.3 → 0.35.4`) are mostly bug fixes, and minor versions (`0.35.x → 0.36.0`) add features. While Untether is pre-1.0, a minor release can carry breaking changes, and occasionally a patch release does too when a fix needs one; these are listed under **breaking** in the changelog. Pre-release `rcN` wheels publish to TestPyPI for staging dogfooding. The [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md) lists every change with linked GitHub issues, and every stable release gets a plain-English summary in [Discussions → Announcements](https://github.com/littlebearapps/untether/discussions/categories/announcements).

Upgrading from v0.35.4 or earlier to **v0.36.0**? Read [Upgrading to v0.36.0](https://littlebearapps.com/help/untether/update/#upgrading-to-v0360) first. Untether's old `auto` permission mode is now called `plan-auto` (`auto` now means Claude Code's own auto mode). `/planmode off` now asks before shell commands, web fetches and MCP tools. An `extra_args` that carries an approval- or sandbox-bypass flag now stops the engine loading. Codex **safe** mode is now a real read-only sandbox, so edits, tests and builds fail there. Unattended cron and webhook runs deny approvals instead of waiting, so give every Claude cron that should act on its own an explicit `permission_mode`. With Loop mode off, Claude can no longer schedule recurring tasks itself.

Moving to **v0.36.1**? It adds the Antigravity CLI engine. In a group chat, changing settings through `/config`, `/planmode` or `/verbose` now needs a group admin, and scheduled Antigravity runs can be held once after the upgrade until someone sends a message in that chat. If you installed Untether's agy plugin with a 0.36.1 pre-release, run `untether agy-gate install` again. Details: [Upgrading to v0.36.1](https://littlebearapps.com/help/untether/update/#upgrading-to-v0361).

Moving to **v0.36.2**? Most installs need no change. In `plan`, `plan-auto`, `auto` and `bypassPermissions` chats, Claude's own "ask first" requests now show Approve / Deny instead of being approved, and scheduled runs deny them. Codex and OpenCode now get a filtered environment, so a variable they read under your own name may need `[security] env_extra_allow`. More Codex `extra_args` flags are refused, an engine with an invalid setting is switched off rather than run on defaults, and webhooks should get ready for `webhook_defaults = "strict"`, the default from v0.37.0. New and opt-in: Codex over `codex app-server`. Details: [Upgrading to v0.36.2](https://littlebearapps.com/help/untether/update/#upgrading-to-v0362).

Moving to **v0.36.3**? It is a security release; read [Upgrading to v0.36.3](https://littlebearapps.com/help/untether/update/#upgrading-to-v0363). If you use Antigravity's **Ask me**, run `untether agy-gate install` again after upgrading: the agy plugin changed so that a hook that crashes still blocks the tool on agy 1.5.25 and later, and Ask me is refused until the plugin is updated. Also new: Claude's `auto` mode pre-approves only reads, Codex on app-server stays read-only in a project you declined to trust, some uploads and webhook file writes (secret and agent config files) are refused, each run gets its own outbox folder, in a group `/auth codex` needs a private chat (and asks for `/auth codex confirm` when Codex is already signed in) while `/ctx set` and `/topic` need an admin, and Codex models that list it get a `persistent` reasoning level.

## How do I uninstall Untether?

```sh
uv tool uninstall untether
# or
pipx uninstall untether

rm -rf ~/.untether/
```

That removes the CLI, all state files (chat preferences, session resumes, trigger history), and your `untether.toml`. If you set up a systemd user unit, also `systemctl --user disable --now untether` and remove the unit file.

The Telegram bot itself lives on Telegram's side — to delete it entirely, talk to [@BotFather](https://t.me/BotFather), pick `/deletebot`, and select your bot. That step is optional; an inactive bot causes no harm beyond squatting the username. Full uninstall walkthrough: [Uninstall Untether](https://littlebearapps.com/help/untether/uninstall/).

## Where can I get help or report a bug?

- **Website** — <https://untether.cc>
- **Help centre** — <https://littlebearapps.com/help/untether/>
- **Documentation** — [`docs/`](https://github.com/littlebearapps/untether/tree/master/docs) covers tutorials, how-to guides, engine references, and architecture.
- **Questions and ideas** — [GitHub Discussions](https://github.com/littlebearapps/untether/discussions): ask in [Q&A](https://github.com/littlebearapps/untether/discussions/categories/q-a), suggest features in [Ideas](https://github.com/littlebearapps/untether/discussions/categories/ideas), and follow [Announcements](https://github.com/littlebearapps/untether/discussions/categories/announcements) for release summaries.
- **Bug reports** — [GitHub Issues](https://github.com/littlebearapps/untether/issues/new/choose).
- **Security issues** — see [SECURITY.md](https://github.com/littlebearapps/untether/blob/master/SECURITY.md) for the responsible-disclosure path.

When filing an issue, include your Untether version (`untether --version`), the engine + version that reproduced the bug, and a relevant excerpt from `journalctl --user -u untether` (or the equivalent log path for your runtime). Sensitive paths and secrets are scrubbed from logs by default but spot-check before pasting.
