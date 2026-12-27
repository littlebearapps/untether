# How-to guides

How-to guides are **goal-oriented recipes**. Pick the task you're trying to accomplish and follow the steps.

If you're learning from scratch, start with **[Tutorials](../tutorials/index.md)**.
If you need exact options and defaults, use **[Reference](../reference/index.md)**.

## Getting started

- [Choose a workflow mode](choose-a-mode.md) (assistant, workspace, or handoff — pick the style that fits)
- [Update Untether](update.md) (upgrade to the latest version)
- [Uninstall Untether](uninstall.md) (remove CLI, config, and state)

## Daily use

- [Switch engines](switch-engines.md) (`/codex`, `/claude`, `/opencode`, `/pi`, `/antigravity`)
- [Use Codex](codex.md) (exec or the opt-in app-server transport, approval policies, trusted projects, plan mode, steer)
- [Use Antigravity CLI](antigravity.md) (Google's `agy`: sign-in, permission modes, Ask me approvals and the agy plugin, effort, quota)
- [Projects](projects.md) (register repos + run from anywhere)
- [Worktrees](worktrees.md) (run work on `@branch` without switching your main checkout)
- [Route by chat](route-by-chat.md) (dedicated chats per project)
- [Topics](topics.md) (forum threads bound to repo/branch + per-topic defaults)
- [Chat sessions](chat-sessions.md) (auto-resume without replying)
- [Cross-environment resume](cross-environment-resume.md) (pick up CLI sessions from Telegram)
- [Context binding](context-binding.md) (bind a chat or topic to a project and branch)
- [Browse files](browse-files.md) (navigate project files from Telegram)

## Interactive control

- [Interactive approval](interactive-approval.md) (approve/deny tool calls from Telegram: Claude Code, Antigravity in Ask me, and Codex on the app-server transport)
- [Plan mode](plan-mode.md) (require a written plan before execution: Claude Code plan mode, Antigravity and Codex Plan first)
- [Model and reasoning overrides](model-reasoning.md) (customise model and reasoning level)
- [Verbose progress](verbose-progress.md) (control progress message detail)
- [Inline settings menu](inline-settings.md) (`/config` — toggle settings with buttons)
- [Steer follow-ups](steer-follow-ups.md) (`/steer` — send a message into a running Claude Code, Codex app-server or Antigravity run)
- [Agent preamble](preamble.md) (the context Untether adds to every prompt)

## Messaging extras

- [Voice notes](voice-notes.md) (dictate and send as text, or have Untether transcribe a recording)
- [File transfer](file-transfer.md) (`/file put` and `/file get`)
- [Export sessions](export-sessions.md) (export transcripts as markdown or JSON)

## Automation

- [Webhooks and cron](webhooks-and-cron.md) (start runs from GitHub, CI, or on a schedule)
- [Schedule tasks](schedule-tasks.md) (`/at` delays, Telegram scheduled messages, Loop mode)

## Cost and usage

- [Cost budgets](cost-budgets.md) (per-run and daily cost limits)
- [Subscription usage](subscription-usage.md) (monitor Claude Code subscription and Antigravity quota from Telegram)
- [Session statistics](session-statistics.md) (`/stats` — runs, actions and time per engine)

## Multi-user and security

- [Group chat](group-chat.md) (shared groups, access control, listen modes)
- [Security hardening](security.md) (access restrictions, token protection, webhook auth)

## Debugging and operations

- [Troubleshooting](troubleshooting.md) (`--debug`, `untether doctor`, common fixes)
- [Operations and monitoring](operations.md) (`/ping`, `/restart`, hot-reload, service management)

## Extending Untether

- [Write a plugin](write-a-plugin.md) (engines, transports, commands)
- [Add a runner](add-a-runner.md) (implement a new engine backend)
- [Dev setup](dev-setup.md) (run from source, two-instance model, tests, linting)

## Not sure where to go?

- If your question starts with "**How do I…**" → you're in the right place.
- If your question starts with "**What are the exact options / defaults?**" → go to **[Reference](../reference/index.md)**.
- If your question starts with "**Why is it designed this way?**" → go to **[Explanation](../explanation/index.md)**.
