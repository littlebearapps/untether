# Use Antigravity CLI

Antigravity CLI (`agy`) is Google's successor to Gemini CLI. From v0.36.1 Untether runs it as its own `antigravity`
engine: send a task from Telegram, watch the progress, and resume the conversation later from chat or a terminal.

It suits you if you want Google's Gemini models (and the Claude and GPT models some Antigravity plans include) next
to your other engines. You choose what the agent may do with a **permission mode**: by default (**Workspace**) it
edits files in the project and runs no commands. **Plan first** gives you a plan to approve before anything
changes, and **Ask me** sends an Approve / Deny card to Telegram before each shell command or other risky tool.

Antigravity CLI is a separate engine from the deprecated Gemini CLI (`gemini`): it has its own engine id, sign-in,
flags and sessions, and a Gemini CLI setup doesn't carry over.

**At a glance**

| | Antigravity in Untether |
|---|---|
| Progress, resume line, `/continue`, voice notes, model and effort | Yes |
| Permission modes | Workspace (default), Plan first, Ask me, Full access. Full access applies only when you choose it (in `/config`, `[antigravity] permission_mode` or a cron's own setting) |
| Approval buttons (Ask me), question buttons, `/steer` | Yes, with [Untether's agy plugin](#telegram-questions-and-steer) installed on the host |
| `/usage` | agy's quota groups and AI credits, at no token cost |
| `/compact` | agy 1.3.5 to 1.5.18 only: agy's own compaction of the chat's conversation. From agy 1.5.25 on (1.6.4 included) agy doesn't offer it headless, so Untether says so and starts nothing ([what to do instead](#compact-the-conversation)). No other agy slash command is passed through |
| Cost | Tokens only, no dollar figure, so `[cost_budget]` never trips |
| Live sessions | Opt-in (`live_sessions = true`, off by default): Workspace and Full access chats keep agy running between messages. See [Live sessions](#live-sessions) |

## Before you start

You need:

- **agy 1.3.1 or newer** on the machine that runs Untether (tested on 1.6.4). An older agy is refused before
  anything starts. agy updates itself; `agy update` forces it.
- **agy signed in** on that machine. Untether never signs in for you.
- **A project** for the chat. Antigravity edits files where it runs, so Untether won't run it in a chat with no
  project bound. A cron or webhook needs its own `project = "…"`, even when its chat has one.
- **Optional: Untether's agy plugin**, for approval buttons (Ask me), question buttons and `/steer`. Install it on
  the host with `untether agy-gate install` once agy is signed in; see
  [Telegram questions and steer](#telegram-questions-and-steer).

### Install agy

```sh
curl -fsSL https://antigravity.google/cli/install.sh | bash
```

The installer puts `agy` in `~/.local/bin`. Untether looks for `agy` on the `PATH` it runs with, then at
`~/.local/bin/agy`, so a systemd or launchd service whose `PATH` leaves that folder out still finds it. For an agy
installed anywhere else, set `[antigravity] cmd` to its path (see [Configuration](#configuration)). The startup
message's "installed engines" line shows whether it was found; if it lists `antigravity` under `not installed`, see
[Antigravity shows as not installed](troubleshooting.md#antigravity-shows-as-not-installed).

### Sign in

!!! note "Google's terms and Google account sign-ins"
    Google's revised [Antigravity terms](https://antigravity.google/terms) (§6, December 2026) permit running the
    unmodified `agy` headless or wrapped by another tool, which is how Untether runs it; Untether never reads your
    Google credentials. They still forbid "sharing, pooling, or reselling individual entitlements across multiple
    users", so **don't let several people drive one person's Google sign-in**, for example in a group chat where
    several members send Antigravity prompts. For a shared bot, use a Gemini API key or a Gemini Enterprise sign-in.
    The full quotes are in the [runner reference](../reference/runners/antigravity/runner.md). This isn't legal
    advice.

Pick one sign-in route:

| Route | What to set |
|---|---|
| **Gemini API key** | `"modelProvider": "gemini"` in `~/.gemini/antigravity-cli/settings.json` **and** `GEMINI_API_KEY` in Untether's environment. You need both. Google bills this per token |
| **Gemini Enterprise / Google Cloud** | `AGY_ADC_AUTH=true`, `GOOGLE_CLOUD_QUOTA_PROJECT` and `GOOGLE_CLOUD_LOCATION` in Untether's environment, with Application Default Credentials on the host |
| **Google account** | Run `agy` once in a terminal on the host and finish the sign-in. It is one person's entitlement: keep it to chats only that person uses. Chats on this route get a one-time notice about Google's terms on their first Antigravity answer |

"Untether's environment" means the service's, not your shell's: on a systemd install put the variables in
`~/.untether/.env` (see [Systemd service](operations.md#systemd-service-linux)). The steps for each route are in
[Switch engines](switch-engines.md#antigravity-cli), and the detail (keyrings,
environment allowlist, proxies) is in the
[runner reference](../reference/runners/antigravity/runner.md#sign-in-routes).

## Select the engine

```
/antigravity list the TODO comments in this repo
/agent set antigravity
```

- `/antigravity <prompt>` uses Antigravity for one message.
- `/agent set antigravity` makes it the default for the chat (or the topic, inside a forum topic).
- A project can default to it with `default_engine = "antigravity"`; see [Projects](projects.md).

If the chat has no project, bind one first with `/ctx set <project>`. Antigravity never runs in the home directory,
`/` or Untether's own directory.

<!-- TODO: capture screenshot: antigravity-config-home — /config home page in an Antigravity chat, showing Permission mode and Effort -->
<!-- <img src="../assets/screenshots/antigravity-config-home.jpg" alt="/config home page in an Antigravity chat with Permission mode and Effort" width="360" loading="lazy" /> -->

## Your first run

Send a task. The progress message is edited in place while agy works:

!!! untether "Untether"
    working · antigravity · 9s · step 2

    ✓ Read `README.md`<br>
    ✓ Edit `docs/notes.md`

When agy finishes, the final message carries the answer, a footer and the resume line:

!!! untether "Untether"
    done · antigravity · 21s · step 3

    Added a "Getting started" section to `docs/notes.md`.

    🏷 dir: my-project | workspace<br>
    🔢 21.4s · 16.8k/1.0k

    ↩️ `agy --conversation 6f1c2a9e-…`

- **The footer** shows the project and the permission mode (plus the model and effort once you set them), and
  this run's duration and tokens. Antigravity reports tokens, not
  dollars, so there is no cost figure.
- **The resume line** is what you copy into a terminal to carry on there.
- **To continue in Telegram**, just send another message in chat mode, or reply to the message. `/continue` picks
  up the most recent conversation run from this project's own directory, including one you started in a terminal
  there. It never picks up a conversation from a parent or child folder: if this folder has none, Untether says so
  and starts nothing. See [Cross-environment resume](cross-environment-resume.md).
- **After `/ctx set`**, your next message goes to the new project's own conversation, or starts one there, because
  Antigravity keeps working in the folder a conversation started in. Switch back to carry on the old one. A conversation from before v0.36.3 comes
  back with its resume line, or with `/continue` while it's still the latest one in this folder and agy doesn't list it for another folder too.
  It goes on in the folder it was started in
  ([#1864](https://github.com/littlebearapps/untether/issues/1864)).

agy sends one answer per run. If it started a background command or a timer, it holds the answer until that
finishes and the progress message shows `⏳ Antigravity is waiting for 1 background task …`.
That isn't a stall.

**Background work.** Commands still running in the background, timers and subagents are listed in a
`⏳ background (N)` block in the progress message, one row each with its elapsed time, and `/ping` counts them.
In practice the rows appear in Full access, because Workspace has no shell, timer or subagent tool. A command that
agy starts as a daemon (a dev server, say) can keep running after the answer; Untether doesn't reliably stop it, so
check for it and stop it yourself when you're done. Details:
[Background tasks and subagents](../reference/runners/antigravity/runner.md#background-tasks-and-subagents-in-the-status-panel).

<!-- TODO: capture screenshot: antigravity-background-block — a Full access run's progress message with the `⏳ background (N)` block listing a 🐚 command and a 🤖 subagent row with elapsed times -->
<!-- <img src="../assets/screenshots/antigravity-background-block.jpg" alt="Antigravity progress message with a background block listing a running command and a subagent" width="360" loading="lazy" /> -->

**An answer held for background work.** Nothing of the held answer shows until the background work has finished, so
the block ends with `agy sends its answer when this work finishes`. If you `/cancel` during that
wait, agy doesn't hand over the answer it was holding; the cancelled message says so. The conversation keeps it,
though: send a message such as "repeat your last answer" to see it.

**After `/cancel`.** The output of a turn you cancelled can appear at the start of agy's next reply in the same
conversation. That is how agy behaves (seen on agy 1.3.3), not something Untether adds; send `/new` if you want a
clean start. If you cancel before agy has started answering, or while work it started is still running, Untether tells agy with your next message not to carry out the
cancelled one ([#1841](https://github.com/littlebearapps/untether/issues/1841), [#1926](https://github.com/littlebearapps/untether/issues/1926)). If you want it after all, ask again.

<!-- TODO: capture screenshot: antigravity-workspace-final — final message of a Workspace run with the model · effort · workspace footer and the agy resume line -->
<!-- <img src="../assets/screenshots/antigravity-workspace-final.jpg" alt="Antigravity final message with footer and agy --conversation resume line" width="360" loading="lazy" /> -->

## Permission modes

Pick the chat's mode in `/config` → **Permission mode** (or `/planmode on` / `off` for Plan first). Workspace,
Plan first and Full access decide up front what agy may do; **Ask me** asks you in Telegram while the run works,
through Untether's own agy plugin. A chat that hasn't picked a mode runs in Workspace (or the
`[antigravity] permission_mode` default): Untether never passes agy's `--dangerously-skip-permissions` unless you
chose Full access, or Ask me with its plugin ready.

| Mode | What Antigravity can do |
|---|---|
| **Workspace** (default) | Read, create and edit files in the project. No shell, web, MCP or subagent tools |
| **Full access** | Everything: every tool is approved, including shell commands, network access and files outside the project |
| **Plan first** | Read the project and write a plan, changing nothing. You get **✅ Approve Plan / ❌ Deny / 💬 Let's discuss**; Approve carries the plan out in Workspace mode. Also `/planmode on` / `off` ([how it works](interactive-approval.md#antigravity-plan-first)) |
| **Ask me** | Read and edit files inside the project on its own; ask you in Telegram, with the command or a diff, before shell commands, web, MCP, subagents, timers and files outside the project. Needs [Untether's agy plugin](#telegram-questions-and-steer) on the host ([more below](#ask-me)) |

!!! warning "After switching to Full access or Ask me, send `/new`"
    agy keeps a conversation on the tools it started with. A conversation that began in **Workspace** (or **Plan
    first**) keeps its no-shell tools after you switch the chat to **Full access** or **Ask me**, even though the
    footer says `full access` / `ask me` — so in Ask me it has no shell to ask you about.

    **Send `/new`, then your message.** The new mode applies from the next new conversation. The `/config` toast
    says the same: `Permission mode: ask me — send /new if you're switching from Workspace or Plan first (not from Full access)`.

**Switching back to Workspace needs `/new` too.** A conversation that began in Full access keeps its shell tool after
you switch to Workspace. When it reaches for the shell, Workspace blocks it and the turn ends on a ⚠️ notice that
says to send `/new` (or pick Full access again). The same goes for Ask me → Workspace and for either → Plan first.
The toasts say so: `Permission mode: workspace — send /new if you're switching from Full access or Ask me (not from Plan first)` (and the
same for plan first), and **Clear override** says `Permission mode: cleared — send /new if this switched between
Workspace / Plan first and Ask me / Full access`. Moving between Workspace and Plan first, or between Ask me and Full
access, needs no `/new`: each pair uses the same tools.

<!-- TODO: capture screenshot: antigravity-permission-mode — /config → Permission mode page for Antigravity on a host without the agy plugin: Workspace / Full access / 🔒 Ask me — set up / Plan first, the 🔐 Telegram approvals button and the "send /new" warning line -->
<!-- <img src="../assets/screenshots/antigravity-permission-mode.jpg" alt="Antigravity Permission mode page with Workspace, Full access, 🔒 Ask me — set up, Plan first, the 🔐 Telegram approvals button and the send /new warning" width="360" loading="lazy" /> -->

<!-- TODO: capture screenshot: antigravity-full-access-toast — the toast after picking Full access: "Permission mode: full access — send /new if you're switching from Workspace or Plan first (not from Ask me)" -->
<!-- <img src="../assets/screenshots/antigravity-full-access-toast.jpg" alt="Toast after picking Full access telling you to send /new" width="360" loading="lazy" /> -->

To set a default for every Antigravity chat, use `permission_mode` under `[antigravity]`
(see [Configuration](#configuration)). A chat's own `/config` choice wins over it.

### Ask me

Ask me is Antigravity's equivalent of Claude Code's
approval buttons. agy runs with all its tools, and Untether's agy plugin holds each tool call until Untether answers:

- **Runs on its own:** reading, listing and searching files inside the project; creating and editing files there
  (and agy's own notes for the conversation).
- **Asks you first:** reading files outside the project, shell commands, web fetches and searches, MCP tools, browser actions, subagents, timers, files
  outside the project, and protected files inside it at any depth (`.agents/`, `.git/`, `.claude/`, `.codex/`,
  `.opencode/`, `.vscode/`, `.github/workflows/`, `.husky/`, `.env` files, `.envrc`, keys, `CLAUDE.md`, `AGENTS.md`
  and similar files other tools run or read as instructions). A nested checkout (a folder with its own `.git`, such
  as a submodule) and Untether's own `@branch` worktrees in `.worktrees/` count as outside the project. So does
  any tool agy adds that Untether doesn't know yet, and a search whose text starts with `-`.

The card shows what would run: `$ git status` with its folder for a shell command (and a warning when it would start
a daemon that keeps running after the turn), the lines added and removed for an edit, each subagent's task for a
subagent, and every argument of any other tool in full — the tool's own first (a web page's address), with ⚠️ on
anything agy's tool doesn't have, on a value hidden because its name looks like a secret, and on anything too long
to show whole. agy's own one-line description comes last as `agy says: …`. Tap **✅ Approve** or **❌ Deny**; for a shell
command, **✅ Always allow this command here** lets that exact command (in that folder) run without asking for the
rest of the conversation. A Deny, or no answer within 15 minutes, blocks the tool and agy is told not to retry it;
the row reads `blocked: denied in Telegram`. A subagent's own tool calls ask too, labelled with the subagent's role.

`/config` → **Diff preview** works here as it does for Claude Code, and only matters in Ask me: **on** makes edits
inside the project ask too, with the diff; **off** leaves the diff off the cards (an edit card still names the file,
and commands always show). Left unset, in-project edits run on their own and the cards that do appear show the diff.

<!-- TODO: capture screenshot: antigravity-ask-me-card — an Ask me approval card for `$ git status` with Approve / Deny / Always allow this command here -->
<!-- <img src="../assets/screenshots/antigravity-ask-me-card.jpg" alt="Antigravity Ask me approval card for a shell command" width="360" loading="lazy" /> -->

Ask me needs [Untether's agy plugin](#telegram-questions-and-steer) on the host. Until it is installed, the button
reads **🔒 Ask me — set up** and opens the plugin's status page. Untether checks the plugin before every Ask me run and
**refuses the run** (nothing starts) when:

- the plugin isn't installed, is disabled (`agy plugin disable`), was edited, or agy doesn't load it for the project;
- the project contains Untether's own code or config (for example a checkout of Untether itself, or the folder
  holding `untether.toml`), which agy could edit to switch approvals off;
- agy loads hooks, plugins, agents or MCP servers there that Untether doesn't manage (in the project's `.agents/`
  folder or your own `~/.gemini/config/`). They run their own commands without asking, so Ask me can't promise to
  ask. An empty `mcp_config.json` is fine: Untether asks agy (`agy mcp list`) whether any server is configured.
  If you set that config up yourself, tap **🔓 Trust current config…** on the refusal (see below).

### Trust your own agy hooks or MCP servers for Ask me

When Ask me is refused only because of agy config Untether doesn't manage, the reply has a **🔓 Trust current
config…** button. Tap it to see exactly what will be trusted (the files and hook groups, and a short digest)
and what that gives up, then tap **✅ Trust**. Send your message again: Ask me now runs in this chat's project, and the
footer says `ask me · trusted agy config`.

- Trusted hooks and MCP servers run their own commands without asking, and they can see each tool call and add
  instructions for agy. agy's own tool calls still need your approval as usual.
- While Ask me runs on a trusted config, **every file edit in the project asks for approval**, because a trusted hook
  could run what was edited. Reads still run on their own.
- Any change to that config, or an agy update, asks again. Scheduled runs (crons and webhooks) never use it.
- In a group, only an admin can trust or revoke. The button works once, in the chat it was posted in, for an hour.
- It can't be offered when agy also loads another `PreToolUse` hook (it could approve or change a call after
  Untether's check) or a custom agent with its own hooks; the reply says so.
- Revoke it any time in `/config` → 🔐 Telegram approvals → **🔒 Revoke trust**.

Workspace and Full access still work in those projects. To shorten the wait for an answer, set
`approval_timeout_s` under `[antigravity]` (60 s or more, never longer than the plugin's own wait).

### What Workspace can and can't do

Workspace runs use a no-shell agent that Untether manages. Its tools are file tools, plus `ask_question`.

| | In Workspace |
|---|---|
| Read, search, create and edit files in the project | Yes |
| Run a shell command (tests, `git`, a build) | No. Antigravity says in plain words that this needs Full access; nothing runs |
| Delete or rename a file | No. A "rename" is a copy: the new file is written and the original stays |
| Web fetches, MCP tools, subagents | No |
| Files outside the project, and ones agy protects inside it (such as `.env`, `.git` and `.vscode`) | Blocked by agy, with a ⚠️ notice |
| Ask you a question | Yes, as buttons with [Untether's agy plugin](#telegram-questions-and-steer); without it the question is skipped and agy carries on |

When agy blocks something, the progress message shows a `⚠️ Blocked` row, the turn stops there, and the reply ends
with how to allow it:

!!! untether "Untether"
    ⚠️ Antigravity was blocked from using a protected file or one outside the project — headless runs can't ask for
    approval, so it stopped there. To allow it: /config → Permission mode → Full access, then /new.

<!-- TODO: capture screenshot: antigravity-blocked-outside-project — a Workspace run with a "⚠️ Blocked: protected file or one outside the project" row and the blocked notice at the end of the reply -->
<!-- <img src="../assets/screenshots/antigravity-blocked-outside-project.jpg" alt="Antigravity blocked from using a file outside the project" width="360" loading="lazy" /> -->

!!! warning "Workspace is not a sandbox"
    Workspace limits the tools the model has. It doesn't stop a run writing a file that something else executes
    later, and it doesn't stop agy's own hooks, plugins or project MCP servers (see
    [Project config Untether warns about](#project-config-untether-warns-about)). Details:
    [Security](security.md#antigravity-permission-modes-and-project-config).

**The managed agent file.** Untether keeps the no-shell agent at
`~/.gemini/config/agents/untether-workspace/agent.md` and rewrites it if it changes, so don't edit it. It does
nothing for your own interactive `agy` unless you pick that agent there.

**Projects with their own agy agents or plugins.** If the project has an `agents`, `agents.json`, `plugins` or
`plugins.json` entry under `.agents/`, Untether doesn't use its agent there, and Workspace runs on agy's default
agent. That agent has a shell tool which agy then blocks, so a shell attempt ends the turn with a
`⚠️ Antigravity was blocked from using a shell command…` notice. See
[Troubleshooting](troubleshooting.md#antigravity-workspace-agent-file-unavailable).

More detail on modes, allow rules and agy's own settings:
[Antigravity CLI — Permission mode](interactive-approval.md#antigravity-cli-permission-mode).

## Telegram questions and steer

With **Untether's agy plugin** installed on the host, an Antigravity run can:

- **Ask you a question.** When agy calls its `ask_question` tool, you get the same question card as Claude Code:
  option buttons, or **Other (type reply)**, or just reply with text. agy carries on with your answer, and the
  progress row becomes `❓ answered: …`. With no answer within 15 minutes, agy is told to use its best judgement.
  Turn it off per chat with `/config` → **Ask mode**.
- **Take a message while it works.** With `/config` → **Follow-up** set to **steer** (or `/steer <text>`), a message
  you send during a run goes into that run before agy's next step, and the progress message shows
  `↪️ steer received: …`. If the run ends before agy takes another step, you get
  `⚠️ The session ended before this message ran — please send it again.`

It works in every permission mode; in Workspace, Plan first and Full access nothing about what agy may do
changes. **Ask me** needs it: the plugin is what holds each tool call for your approval. Without the plugin,
Antigravity works as before: questions are skipped (agy carries on with its own default), follow-ups queue, and Ask
me is refused.

<!-- TODO: capture screenshot: antigravity-question-card — an Antigravity ask_question card in Telegram with option buttons and Other (type reply), and the progress row above it -->
<!-- <img src="../assets/screenshots/antigravity-question-card.jpg" alt="Antigravity question card with option buttons and Other (type reply)" width="360" loading="lazy" /> -->

**Install it on the host** (not from Telegram — it is shared by every agy on that machine):

```sh
untether agy-gate install          # via agy's own `agy plugin install`
untether agy-gate status           # what's installed
untether agy-gate status --project ~/my-project   # does agy load it there? (agy -p /hooks, no model turn)
untether agy-gate uninstall
```

Useful options: `install --dry-run` prints the files and where they would go without writing anything;
`install --wait-s <seconds>` sets how long a question or approval waits for an answer (900 by default);
`status --canary` also sends one trivial agy turn (about 13k tokens) to check the hooks really reach Untether;
`--agy <path>` points any of them at a particular agy binary (otherwise the `cmd` under `[engines.antigravity]` or
`[antigravity]` in the instance's config, then `agy` on `PATH`); `--config-path <file>` picks the config (default:
`UNTETHER_CONFIG_PATH`, then `~/.untether/untether.toml`), so a second instance uses the agy it runs. `status` exits with status 1 when the plugin isn't ready.

<!-- TODO: capture screenshot: antigravity-agy-gate-status — terminal output of `untether agy-gate status --project <folder>` with the plugin installed and loaded (crop out the home folder path) -->
<!-- <img src="../assets/screenshots/antigravity-agy-gate-status.jpg" alt="Terminal output of untether agy-gate status --project showing the plugin installed and loaded for the project" width="360" loading="lazy" /> -->
Install writes only `~/.gemini/config/plugins/untether-gate/` (`plugin.json`, `hooks.json` and Untether's
`.untether-managed` record). Its hooks start with a check for a marker that only Untether-started agy runs carry, so
your own `agy` sessions never run any Untether code. Install and uninstall refuse to touch a plugin folder that
Untether didn't install or that was edited since (`--force` overrides). No restart is needed: Untether checks the
plugin before each run (cached for an hour per project). `/config` → **Permission mode** → **🔐 Telegram
approvals** shows the same status, read-only, with a **Re-check** button.

**Scheduled runs** never show a question: cron and webhook runs answer it themselves ("nobody can answer
questions… proceed with reasonable defaults").

**If the plugin folder was changed** after install, attended runs show a ⚠️ row and run without questions or
steer, and scheduled runs are held, because its hooks run their own commands in every agy session on the host.
Run `untether agy-gate status`, then `untether agy-gate install --force` if you didn't change it.

**After upgrading Untether, run `untether agy-gate install` again** whenever the new version changes the plugin's
files. v0.36.3 does: it ships plugin version 3, whose hook command blocks the tool whenever Untether's hook
crashes, times out or prints something that isn't a decision (agy 1.5.25 and later would otherwise run the tool),
and the hook gives up at least 20 s before agy's own hook timeout
([#1476](https://github.com/littlebearapps/untether/issues/1476)). Until you reinstall,
`untether agy-gate status` says `plugin version 2 from an earlier Untether` (or `1`), Ask me is refused
("the plugin is from another Untether version — run `untether agy-gate install` on the host to update it"), attended runs show `⚠️ Untether's agy plugin (untether-gate) is from another Untether version …` and run
without questions or steer, and scheduled agy runs are held.

## Models and effort

- **Model.** `/model set <id>` sets the chat's model and `/model clear` goes back to agy's default. Run
  `agy models` on the host for the list of ids (it lists each one with its level as a suffix). An id that ends in its effort (`gemini-4-hydrogen-medium`) fixes
  the level, and Untether passes no `--effort` with it. The same id without the suffix (`gemini-4-hydrogen`) lets
  you pick the level in `/config` → **Effort**; with none picked, agy 1.3.4 and newer use the model's default
  level (agy 1.3.1 to 1.3.3 refuse to start, and the run stops with `That model needs an effort level`).
- **Effort.** `/config` → **Effort** offers the levels agy lists for the chat's model, from Low up to Xhigh or Max
  where the model takes them. A Gemini Pro id, for example, offers Low and High only, and a fixed-effort model
  shows no level buttons.

If a saved level isn't one the model accepts, the run drops it and shows
`⚠️ Effort <level> isn't available for <model>, so agy used its default`. See
[Antigravity effort](model-reasoning.md#antigravity-effort).

**Context use.** With a model set for the chat, the first line of a progress message and answer can end with
`~3% ctx`: the tokens the model last read, as a share of the context window Google publishes for that model. It
is an estimate, and a deliberately cautious one for Gemini Neon, Helium and Orchestrator: Google's Antigravity page says
up to 512K tokens, agy's own status line about 1M, and Untether uses 512K. agy doesn't report a window, and it compacts a conversation on its own schedule, so a low figure
doesn't mean compaction is far off ([`/compact`](#compact-the-conversation) compacts on demand). After a compaction,
yours or agy's own, a count follows in brackets: `~5% ctx (1)`, or `🗜️ 1` with no model set. The count stays with
the conversation and starts again after `/new`.
With no model set (agy's default), or a model Untether has no published figure for, no percentage is shown. Details:
[Context use](../reference/runners/antigravity/runner.md#context-use-n-ctx).

<!-- TODO: capture screenshot: antigravity-effort-limited — /config → Effort page in an Antigravity chat whose model is set without an effort suffix, showing only the levels that model accepts -->
<!-- <img src="../assets/screenshots/antigravity-effort-limited.jpg" alt="Effort page for an Antigravity model, showing only the levels the model accepts" width="360" loading="lazy" /> -->

## Compact the conversation

Send `/compact` to have agy summarise the chat's conversation and free up its context window. This works with agy
1.3.5 to 1.5.18; newer agy releases don't offer it headless (see the first point below). Untether passes it
to agy as agy's own command (it is the only agy slash command that gets through; anything else starting with `/`
still reaches the model as text) and answers
`🗜️ Context compacted (manual)` when agy reports the compaction. agy doesn't say how much smaller the context got,
so there is no token figure: the `~N% ctx` on your next message shows the drop. `/compact <message>` compacts and
then answers the message, under a `🗜️ Context compacted.` line.

- agy 1.5.25 and later (checked up to 1.6.4) don't offer `/compact` headless. Untether checks first, at no token
  cost, and if it isn't offered replies `Compaction isn't available: …`, starts nothing and keeps the conversation.
  What you can do instead, all native to agy:
  - nothing: agy still compacts long conversations on its own, and each compaction is counted in the status line
    (`~5% ctx (1)`);
  - compact by hand in agy's own terminal on the host: run `agy --conversation <id>` with the id from the chat's
    resume line (`↩️ agy --conversation …`), type `/compact`, wait for `Conversation compacted`, quit, then carry on
    in Telegram as usual. Do this while the chat isn't running anything;
  - or send `/new` to start a fresh conversation.

  `agy conversations compact` is something else: it shrinks old conversation files on disk and doesn't free any
  context.
- In a new chat, or after `/new`, there is nothing to compact: Untether replies
  `Nothing to compact: this chat has no Antigravity conversation in this project yet.` and starts nothing.
- Sent while a run is working, `/compact` waits its turn like any follow-up and runs when that run ends. It is
  never steered into the running turn, even with `/steer` mode on.
- It runs in the chat's permission mode. Compaction runs no tools, so it asks for no approvals.

## Usage and quota

Send `/usage` in an Antigravity chat to see agy's quota groups (for example a 5-hour and a weekly limit per model
group, each with a bar, the percentage used and the reset time), your remaining AI credits, then the last
session's token totals. Checking costs no tokens.

- Footers show tokens for the run; there is no dollar cost.
- A quota line can follow an answer. Turn it on in `/config` → **Cost & usage** → **Subscription usage** to see
  `⚡ Gemini Models 5h: 12% | wk: 3%` after each run; with it off, a line appears only once a limit reaches 70 %.
  The line is taken from your last `/usage`, for up to 15 minutes, so it never slows an answer down. Send `/usage`
  again for current numbers.
- `/stats auth` shows which sign-in route agy is set to use, for up to an hour after an Antigravity run (nothing
  straight after a restart). It doesn't start agy or test the sign-in.
- `[cost_budget]` limits count dollars, so they never trip for Antigravity.
- When a quota is used up, the run ends with `This Antigravity quota is used up. /usage shows when each group
  resets`, and Untether doesn't retry. Running out of AI credits ends it with `Antigravity's AI credits balance is
  too low to continue`.

Sample output: [Cost budgets → Antigravity](cost-budgets.md#antigravity).

<!-- TODO: capture screenshot: antigravity-usage-quota — /usage in an Antigravity chat showing the quota groups with bars and reset times, the "AI credits: … remaining" line, then the last session's tokens -->
<!-- <img src="../assets/screenshots/antigravity-usage-quota.jpg" alt="/usage in an Antigravity chat showing agy quota groups, remaining AI credits and the last session's tokens" width="360" loading="lazy" /> -->

## Scheduled runs

Cron and webhook runs work with Antigravity, with these rules that differ from chat:

- **They never inherit Full access or Ask me.** A cron gets either only from its own `permission_mode` (`"full"` or
  `"ask"`), and a webhook the same way (from v0.36.2; `"full"` on a webhook also needs
  `allow_unsafe_permission_mode = true`, see [Webhook run options](webhooks-and-cron.md#webhook-run-options)). A chat's (or
  `untether.toml`'s) Full access or Ask me runs a scheduled run as Workspace. A cron with `permission_mode = "ask"`
  has nobody to tap Approve: reads and in-project edits run, everything that would ask is denied at once, and the
  answer ends with a `🔒 unattended … nobody to approve` footer. A scheduled run in **Plan first** (the chat's mode or
  the cron's own) posts the plan and changes nothing, with a `🔒 unattended … denied plan approval` footer; set
  `permission_mode = "workspace"` on a cron that should make the change.
- **They never show a question card.** Cron and webhook runs answer agy's questions themselves and carry on with
  reasonable defaults.
- **They are held when the project's agy config changed** since someone last ran Antigravity in that chat (next
  section). The next message someone sends in the chat runs with the changed config and shows what changed in
  a ⚠️ row; the schedule runs again after that. An `/at` or `/loop` run doesn't release it. Check the files the
  message lists first if you didn't change them. When the change is to Untether's own agy plugin, the message says
  so, and only reinstalling it on the host (`untether agy-gate install --force`) releases the hold.
- **A Workspace run is held while agy's own tool-permission setting can't be read.** Untether checks it with
  `agy -p /config` before the run; if that fails or returns no value, the scheduled run replies `Untether couldn't
  read agy's tool-permission setting before this run …` and nothing starts. Nothing needs changing: the next fire
  checks again. A run you start from the chat goes ahead with a ⚠️ row instead, as long as agy reports the setting
  when it starts.

```toml
[[triggers.crons]]
id = "nightly-notes"
schedule = "0 2 * * *"
chat_id = -1001234567890
project = "myapp"          # Antigravity needs a project
engine = "antigravity"
permission_mode = "full"   # only if this cron needs shell commands
prompt = "Update docs/notes.md from today's commits."
```

See [Schedule tasks](schedule-tasks.md) and [Webhooks and cron](webhooks-and-cron.md).

## Live sessions

Off by default. Turn them on and an Antigravity chat in **Workspace** or **Full access** keeps its agy process
running for about a minute after each answer. A message you send in that minute goes straight into the same
process as the next turn, so it skips agy's start-up (about two seconds) and the reply carries `✓ turn complete`.
After a minute with nothing sent, the process closes by itself, without a message in the chat. The next message
starts agy again on the same conversation, as before.

```toml
[antigravity]
live_sessions = true
```

With `watch_config = true` the setting is picked up without a restart; otherwise restart Untether after changing it. Each warm chat holds one agy process of about 270 MB.

- **Ask me, Plan first, scheduled runs and `/compact` always start agy afresh**, with the setting on or off.
- **Changing the chat's model, effort, permission mode or project** closes the warm process; your message then
  starts agy with the new setting.
- **`/cancel` while agy is answering** stops the process, as it always has. The conversation is kept, and the next
  message picks it up.
- **`/steer` works the same way:** it needs [Untether's agy plugin](#telegram-questions-and-steer) and reaches the
  turn that is running.
- `/new`, `/continue` and `/compact` close an idle process first, so only one agy ever works on the conversation.

!!! warning "Don't resume a warm conversation in a terminal"
    Untether can't see agy sessions you start yourself. If you run `agy --conversation <id>` (or `agy -r`) on a
    conversation while its Telegram chat still has agy running, two agy processes write to the same
    conversation. Wait a minute after the last answer, or send `/cancel` in the chat, before you resume it in a
    terminal.

## Project config Untether warns about

agy runs its own hooks, plugins, custom agents and `.agents/mcp_config.json` MCP servers in **every** mode,
Workspace included, and without a tool call. Untether can't stop them, so it tells you about them:

- **First run in a project that has such config:** a ⚠️ row says the project has agy hooks, plugins or MCP servers
  that Untether doesn't manage. Review them if you didn't add them.
- **A run changed that config** (or files other engines act on, such as `.claude/`, `.mcp.json` or
  `.github/workflows/`): a ⚠️ row after the run asks you to review it before sending another message. Claude
  Code's worktrees in `.claude/worktrees/` aren't part of this check: each one is its own checkout.
- **Scheduled runs** are held while the config differs from what a run someone started from the chat last showed,
  or while Untether can't finish the check. A changed config is released by the next message a person sends in
  the chat; a check that can't finish (too many files, or a config file Untether can't read with certainty) holds
  them until it succeeds.

This is a tripwire with known limits, not isolation. The limits are listed in the
[runner reference](../reference/runners/antigravity/runner.md#agy-hooks-plugins-and-mcp-servers).

## Not supported yet

- Ask me beside another agy `PreToolUse` hook, or a custom agent with its own hooks: refused, and that config
  can't be trusted. Other agy config Untether doesn't manage can be trusted (see above).
- Approval buttons, question buttons and `/steer` without [Untether's agy plugin](#telegram-questions-and-steer)
  on the host.
- Live sessions in Ask me and Plan first, and by default: unless you turn them on, each message is its own agy run.
  Even when they are on there is no status message after the answer and no `🔔 Background task finished`
  follow-up (agy holds its answer until its background work ends).
- Claude Code's extras: the Pause & Outline Plan button, Loop mode and a
  progress row when the conversation is compacted automatically (agy's own compactions are only counted in the
  status line; `/compact` is confirmed).
- agy's other slash commands: only `/compact` is passed through, on agy versions that offer it headless (see
  [Compact the conversation](#compact-the-conversation)); any other `/`-leading message reaches the model as
  text.
- agy's own Auto mode (`--mode auto`, agy 1.3.5): none of the permission modes uses it. Workspace never runs shell
  commands, and Auto runs the ones it judges safe.
- Images as image input: a Telegram photo reaches agy as a saved file path.
- Subagent detail: each subagent gets a row in the `⏳ background` block, but its own steps, output and token use
  aren't shown, and a subagent that failed looks the same as one that finished.
- `/export` after a restart: the export comes from Untether's own memory of the session, so it is empty once
  Untether restarts and never includes turns run in a terminal.

The full comparison with other engines is in the
[engine compatibility matrix](../reference/runners/index.md).

## If something goes wrong

- [Antigravity shows as not installed](troubleshooting.md#antigravity-shows-as-not-installed)
- [Antigravity says it isn't signed in](troubleshooting.md#antigravity-says-it-isnt-signed-in)
- [Antigravity says it can't run shell commands after I switched to Full access](troubleshooting.md#antigravity-says-it-cant-run-shell-commands-after-i-switched-to-full-access)
- [Antigravity was blocked from using a shell command or a file outside the project](troubleshooting.md#antigravity-was-blocked-from-using-a-shell-command-or-a-file-outside-the-project)
- [Antigravity Ask me is refused](troubleshooting.md#antigravity-ask-me-is-refused) (plugin not installed, not loaded
  for the project, or from another Untether version)
- [Antigravity says its quota or AI credits are used up](troubleshooting.md#antigravity-says-its-quota-or-ai-credits-are-used-up)
- [Antigravity seems stuck after answering](troubleshooting.md#antigravity-seems-stuck-after-answering)
- [A scheduled Antigravity run was refused because its workspace config changed](troubleshooting.md#a-scheduled-antigravity-run-was-refused-because-its-workspace-config-changed)
- [A scheduled Antigravity run says it couldn't read agy's tool-permission setting](troubleshooting.md#a-scheduled-antigravity-run-says-it-couldnt-read-agys-tool-permission-setting)
- ["Antigravity needs a project"](troubleshooting.md#antigravity-needs-a-project)

Everything else is under [Troubleshooting → Antigravity CLI](troubleshooting.md#antigravity-cli), and each message
is listed in the [error reference](../reference/errors.md#antigravity-messages).

## Configuration

All five keys are optional.

=== "untether config"

    ```sh
    untether config set antigravity.model "gemini-4-hydrogen-medium"
    untether config set antigravity.permission_mode "workspace"
    ```

=== "toml"

    ```toml
    [antigravity]
    model = "gemini-4-hydrogen-medium"  # passed to agy as the model; ids from `agy models`
    cmd = "~/.local/bin/agy"           # path to agy (default: agy on PATH, then ~/.local/bin/agy)
    permission_mode = "workspace"      # workspace (default) | ask | plan | full
    approval_timeout_s = 900           # Ask me: how long a card waits (60–3000 s)
    live_sessions = false              # true: keep agy running between messages (Workspace / Full access)
    ```

`permission_mode = "full"` makes Full access the default for every Antigravity chat that hasn't picked a mode.
Chats with an existing Workspace conversation still need `/new`. There is no `untether.toml` key for the effort
level: set it per chat in `/config` → **Effort**, or use a model id that names it. Sign-in is configured in agy and
the service environment, not here. Full key reference: [Config reference](../reference/config.md#antigravity).

## Related

- [Switch engines](switch-engines.md#antigravity-cli) — install, sign-in routes and the Google terms note
- [Interactive approval](interactive-approval.md#antigravity-cli-permission-mode) — permission modes in detail
- [Security](security.md#antigravity-permission-modes-and-project-config) — what each mode does and doesn't protect
- [Antigravity runner reference](../reference/runners/antigravity/runner.md) — flags, errors, log events
