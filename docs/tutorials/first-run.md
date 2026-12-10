# First run

This tutorial walks you through sending your first task, watching it execute, and learning the core interaction patterns. Your agent runs on your machine; you control it from [Telegram](https://telegram.org) on whatever device is in your hand.

**What you'll learn:** How Untether streams progress, how to continue conversations, and how to cancel a run.

## 1. Start Untether in a repo

Untether runs agent CLIs in your current directory. Navigate to a repo you want to work in:

```sh
cd ~/dev/your-project
untether
```

Untether keeps running in your terminal. In Telegram, your bot will post a startup message like:

!!! untether "Untether"
    🐕 **untether is ready** (v0.36.1)

    *default engine:* `codex`<br>
    *installed engines:* `claude, codex, opencode` (not installed: amp, antigravity, gemini, pi)<br>
    *mode:* `assistant`<br>
    *directories:* `api, happy-gadgets, website`

    Send a message to start, or /config for settings.

    📖 Click here for help | 🐛 Click here to report a bug

The message is compact by default — diagnostic lines only appear when they carry signal. This tells you:

- Which engine is the default and which engines are installed
- Which projects (`directories`) are registered — `none` means Untether runs in the directory you started it from
- Which **workflow mode** you're in (`assistant`, `workspace`, or `handoff`)
- Any engine issues (missing, misconfigured) when relevant

!!! tip "What mode am I in?"
    The startup message shows `mode: assistant`, `mode: workspace`, or `mode: handoff`. This determines how conversations continue — assistant auto-resumes, workspace uses forum topics, and handoff shows resume lines for terminal use. See [Choose a workflow mode](../how-to/choose-a-mode.md) for details.

!!! note "Untether runs where you start it"
    The agent will see files in your current directory. If you want to work on a different repo, stop Untether (`Ctrl+C`) and restart it in that directory—or set up [projects](projects-and-branches.md) to switch repos from chat.

## 2. Send a task

Open Telegram and send a message to your bot:

!!! user "You"
    explain what this repo does


## 3. Watch progress stream

Untether immediately posts a progress message and updates it as the agent works:

!!! untether "Untether"
    starting · codex · 0s

As the agent calls tools and makes progress, you'll see updates like:

!!! untether "Untether"
    working · codex · 12s · step 3

    ✓ tool: read: readme.md<br>
    ✓ tool: read: docs/index.md<br>
    ✓ tool: read: src/untether/runner.py

The progress message is edited in-place.

<img src="../assets/screenshots/progress-streaming.jpg" alt="Progress message streaming in Telegram with action list" width="360" loading="lazy" />

## 4. See the final answer

When the agent finishes, Untether sends a new message and replaces the progress message, so you get a notification.


!!! untether "Untether"
    done · codex · 11s · step 5
    
    Untether is a Telegram bridge for AI coding agents (Claude Code, Codex, OpenCode, Pi, Antigravity CLI). It lets you run agents from chat, manage multiple projects and git worktrees, stream progress (commands, file changes, elapsed time), and resume sessions from either chat or terminal. It also supports file transfer, group topics mapped to repo/branch contexts, and multiple engines via chat commands, with a plugin system for engines/transports/commands.

    `codex resume 019bb89b-1b0b-7e90-96e4-c33181b49714`


<img src="../assets/screenshots/final-answer-footer.jpg" alt="Final answer with model/cost footer and resume line" width="360" loading="lazy" />

The footer shows which engine, model, and mode were used, plus cost if available. With Claude Code, the status line also ends with how full the context window is, e.g. `done · claude · 1m 36s · step 10 · 62% ctx` (Codex on the app-server transport shows its own figure; Antigravity CLI shows an estimate, `~3% ctx`, when the chat has a model set), followed by a count in brackets once the session has been compacted, e.g. `62% ctx (1)`. When resume lines are enabled, a line like `codex resume abc123` (or `agy --conversation …` for Antigravity CLI) appears too—that's how Untether knows which conversation to continue.

## 5. Continue the conversation

How you continue depends on your mode.

**If you're in chat mode:** just send another message (no reply needed).

!!! user "You"
    now add tests for the API

Use `/new` any time you want a fresh thread.

**If you're in stateless mode:** **reply** to a message that has a resume line.

!!! untether "Untether"
    done · codex · 11s · step 5

    !!! user "You"
        what command line arguments does it support?

Untether extracts the resume token from the message you replied to and continues the same agent session.

!!! tip "Reply-to-continue still works in chat mode"
    If resume lines are visible, replying to any older message branches the conversation from that point.
    Use `show_resume_line = true` if you want this behaviour all the time.

!!! tip "Reset with /new"
    `/new` cancels any running task and clears stored sessions for the current chat or topic.

!!! tip "Sending while the agent is still working"
    A message you send mid-run is queued: it runs as the next turn once the current one finishes. With Claude Code, Codex on the app-server transport, or Antigravity CLI with Untether's agy plugin installed, you can send `/steer <text>` instead to slip it into the running turn — see [Steer follow-ups](../how-to/steer-follow-ups.md).

## 6. Cancel a run

Sometimes you want to stop a run in progress—maybe you realise you asked the wrong question, or it's taking too long.

While the progress message is showing, tap the **cancel** button or reply to it with:

!!! untether "Untether"
    working · codex · 12s · step 3

    !!! user "You"
        /cancel

Untether sends `SIGTERM` to the agent process and posts a cancelled status:

<img src="../assets/screenshots/cancel-button.jpg" alt="Cancel button on progress message and the resulting cancelled status" width="360" loading="lazy" />

!!! failure ""
    cancelled · codex · 12s

    `codex resume 019bb89b-1b0b-7e90-96e4-c33181b49714`

If a resume token was already issued (and resume lines are enabled), it will still be included so you can continue from where it stopped.

!!! note "Cancel only works on progress messages"
    If the run already finished, there's nothing to cancel. Just send a new message or reply to continue.

## 7. Try a different engine

Want to use a different engine for one message? Prefix your message with `/<engine>`:

!!! user "You"
    /claude explain the error handling in this codebase

This uses Claude Code for just this message. The resume line will show `claude --resume ...`, and replies will automatically use Claude Code.

Available prefixes depend on what you have installed: `/claude`, `/codex`, `/opencode`, `/pi`, `/antigravity` (plus `/gemini` and `/amp`, which still work but are deprecated and no longer supported). Antigravity CLI only runs in a chat with a project, so bind one first (`/ctx set <project>`; see [Use Antigravity CLI](../how-to/antigravity.md#select-the-engine)).

!!! tip "Set a default engine"
    Use `/config` → Engine & model to change the default engine from Telegram, or `/agent set claude` for quick per-chat overrides.

## What just happened

Key points:

- Untether spawns the agent CLI as a subprocess
- The agent streams JSONL events (tool calls, progress, answer)
- Untether renders these as an editable progress message
- When done, the progress message is replaced with the final answer
- Chat mode auto-resumes; resume lines let you reply to branch

## Troubleshooting

**Progress message stuck on "starting" (or not updating)**

The agent might be doing something slow (large repo scan, network call). Wait a bit, or `/cancel` and try a more specific prompt.

**Agent CLI not found**

The agent CLI isn't on your PATH. Install the CLI for the engine you're using (e.g., `npm install -g @openai/codex`) and make sure the install location is in your PATH. For Antigravity CLI, Untether also looks in `~/.local/bin/agy` (where agy's installer puts it) and at `[antigravity] cmd` if your config sets one.

**Bot doesn't respond at all**

Check that Untether is still running in your terminal. You should also see a startup message ("untether is ready") from the bot in Telegram. If not, restart it.

**Resume doesn't work (starts a new conversation)**

Make sure you're **replying** to a message that contains a resume line. If you hid resume lines (`show_resume_line = false`), turn them on or use chat mode to continue by sending another message.

## Next

You've mastered the basics. Next, learn how to control Claude Code's actions in real time with Telegram buttons.

[Interactive control →](interactive-control.md)
