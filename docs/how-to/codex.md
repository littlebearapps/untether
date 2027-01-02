# Use Codex

Codex is OpenAI's coding agent CLI. Untether runs it as the `codex` engine: send a task from Telegram, watch the
progress, and resume the thread later from chat or a terminal. It uses your ChatGPT plan (or an API key), so there is
nothing extra to pay for through Untether.

Untether can talk to Codex in two ways, called **transports**:

- **exec** (the default) runs `codex exec` once per message. Codex works on its own, with no prompts: you pick
  **Full auto** or **Safe** before the run.
- **app-server** (opt-in, new in v0.36.2) runs Codex's own `codex app-server`. It adds approval cards, plan mode,
  question buttons, `/steer`, live sessions, `/compact` and context % in the status line.

It is the same engine either way: the same `/codex` directive, the same resume lines, and a chat keeps its Codex
thread when you switch.

**At a glance**

| | exec (default) | app-server (opt-in) |
|---|---|---|
| Progress, resume line, `/continue`, voice notes, model and reasoning | Yes | Yes |
| `/usage` (your ChatGPT plan quota), `/auth codex`, Web search setting | Yes | Yes |
| Approval policy | Full auto, Safe | Full auto, Safe, Ask me, Ask before writes, Auto-review, Plan first |
| Approval cards, diff preview | No | Yes, in Ask me and Ask before writes |
| Plan mode with a plan card, question buttons | No | Yes |
| `/steer`, Follow-up = Steer | No: follow-ups queue | Yes |
| Live sessions (Codex stays running between messages) | No | Yes |
| `/compact`, `N% ctx` and a 🗜️ row when Codex compacts | No | Yes |
| Cost | Tokens only, no dollar figure | Tokens only, no dollar figure |

## Before you start

You need:

- **The Codex CLI** on the machine that runs Untether: `npm i -g @openai/codex`. Untether finds `codex` on its
  `PATH`. The app-server transport needs codex-cli 0.169.0 or newer.
- **Codex signed in** on that machine (see below).
- **A trusted project** if you want Codex to write files on the app-server transport. See
  [Trusted projects](#trusted-projects).

## Sign in

Codex signs in through its own CLI, and Untether never sees your password or token.

- **ChatGPT plan (most people).** Run `codex login` once in a terminal on the host and finish the sign-in.
- **From Telegram.** Send `/auth codex`. Untether runs `codex login --device-auth` and sends you the link and code;
  open the link on any device and enter the code. Use this when the host's sign-in has expired and you're away
  from a terminal. Only one sign-in can run at a time. Send it in a private chat with the bot: in a group Untether
  refuses (`🔒 /auth codex posts a sign-in code, so run it in a private chat with the bot.`), because anyone who reads
  the code could redeem it and take over the host's Codex sign-in. When `admin_user_ids` is set, only those users can
  run it. `codex login` gets the same filtered environment as Codex runs, not Untether's whole service environment
  ([#1582](https://github.com/littlebearapps/untether/issues/1582)).
  If Codex is already signed in, Untether asks first: Codex deletes the current sign-in as soon as the flow starts,
  for every chat and instance on the host. Send `/auth codex confirm` to go ahead. Untether keeps a private copy of
  `auth.json` and puts it back if the new sign-in doesn't finish (it fails, times out or is stopped); if the bot
  restarts mid-flow, the next `/auth codex` puts it back ([#1655](https://github.com/littlebearapps/untether/issues/1655)).
- **API key.** Codex reads `CODEX_API_KEY` (and its other `CODEX_*` settings) from Untether's environment. Untether
  passes Codex only an allowlist of environment variables: if your own Codex config reads a key under another name
  (a provider `env_key`, an MCP `env_vars` entry), add that name to `[security] env_extra_allow`.

## Select the engine

- For one message: start it with `/codex`, for example `/codex add a --verbose flag`.
- For the chat (or forum topic): `/agent set codex`.
- For a project: `default_engine = "codex"` under `[projects.<name>]`.

See [Switch engines](switch-engines.md) for how these combine.

## Exec or app-server

Exec is the default for every install. To use app-server, set the transport in `untether.toml`:

=== "untether config"

    ```sh
    untether config set codex.transport "app-server"
    ```

=== "toml"

    ```toml
    [codex]
    transport = "app-server"   # "exec" (default) or "app-server"
    ```

`[engines.codex]` works as well as `[codex]`. With `watch_config = true` the change applies from the next message
(a run already working keeps its transport); otherwise restart Untether. To go back, set `"exec"` or remove the key.
Your chats keep their Codex threads either way.

Before the first app-server run, Untether checks that the installed Codex CLI speaks the protocol it needs (a quick
check that uses no tokens). If it doesn't, the run is refused with a message naming your Codex version and the
fallback, `transport = "exec"`.

Two settings work differently on app-server:

- `profile` isn't supported: `codex app-server` has no `--profile`, so the engine won't load with both set.
- `extra_args` accepts only `-c`, `--enable`, `--disable` and `--strict-config`.

## Approval policy

Pick a policy in `/config` → **Approval policy**. Codex asks when an action needs more than its sandbox allows, not
before every tool like Claude Code.

| Policy | What Codex does | Transport |
|---|---|---|
| **Full auto** (default) | No prompts; uses your Codex sandbox setting | Both |
| **Safe** | Read-only, no prompts. Tests, builds and installs fail because they can't write | Both |
| **Ask me** | Edits files in the project on its own; asks you before network access, files outside the project or commands its rules flag | app-server |
| **Ask before writes** | Read-only; asks you before every file change and every command that needs more | app-server |
| **Auto-review** | Like Ask me, but Codex's own reviewer decides instead of you (uses more of your plan) | app-server |
| **Plan first** | Codex plans without changing anything, then you approve the plan | app-server |

On exec, Ask me, Ask before writes, Auto-review and Plan first are refused before the run, with a message saying
they need the app-server transport. Nothing starts and the chat's session is kept.

### Approval cards

In Ask me and Ask before writes, each request Codex makes (a command, a file change, network access or extra
permissions) posts a card in the chat. A command card shows the exact command; a file-change card shows the diff
(turn **Diff preview** off in `/config` to see only the paths). The buttons send Codex's own answers:

- **✅ Approve**: this once.
- **🔁 Allow for session**: this command (or these files, or this host) without asking again until the Codex session
  closes (see [Steer and live sessions](#steer-and-live-sessions)). A file card's button names the file, or says how many
  files, and any later edit to them goes through without a card. If Codex asks for a whole folder, the button just says
  **Allow for session** and the card names the folder.
- **📌 Always allow**: saved on this host in Codex's own rules file, when Codex offers it.
- **❌ Deny**: Codex carries on without it.
- **🛑 Stop**: ends the turn. Tell Codex what to do differently in your next message.

A card for a sub-agent's request says "(sub-agent)". If Codex withdraws a request, its card closes. A card has no
time limit, and while one is open the stall watchdog treats the wait as expected.

Full detail: [Interactive approval → Codex](interactive-approval.md#codex-cli-approval-policy).

### Trusted projects

Untether never marks a project as trusted for you. Codex decides what may write, and a writable sandbox in a project
Codex doesn't know would make Codex save it as trusted. So on app-server, **Full auto, Ask me and Auto-review run
read-only in a project Codex doesn't list as trusted**, and a ⚠️ row says why (on Full auto, where Codex can't ask, a new session's answer says so too, [#1919](https://github.com/littlebearapps/untether/issues/1919)). That includes a project marked
`trust_level = "untrusted"`, which got a writable sandbox before v0.36.3
([#1581](https://github.com/littlebearapps/untether/issues/1581)). There, a request from Codex to write outside the
sandbox always comes to you as an approval card: on Auto-review, Codex's own reviewer isn't used ([#1675](https://github.com/littlebearapps/untether/issues/1675)).
Codex also skips an untrusted project's `.codex/`
settings and MCP servers (on both transports).

To trust a project, add it to `~/.codex/config.toml` (or run `codex` in the folder once and accept its prompt):

```toml
[projects."/path/to/repo-root"]
trust_level = "trusted"
```

Codex looks for an entry for the working folder, then for its git repository root. It doesn't look at parent
folders, so a nested repo, a linked worktree (a run on an `@branch`) or a submodule needs its own entry. For an `@branch`
that is the worktree's folder (`git worktree list` shows it), also when the project itself is trusted.

If your own Codex settings say `sandbox_mode = "read-only"`, Full auto is read-only too, and a ⚠️ row says that ([#1919](https://github.com/littlebearapps/untether/issues/1919)).

## Plan mode

On app-server, `/planmode on` (or `/config` → Approval policy → **Plan first**) runs each turn in Codex's own Plan
mode: read-only, asking before anything more, and the plan is the answer. A plan card follows:

- **✅ Approve Plan** runs "Implement the plan." on the same thread in Ask me. The answer starts `📋 Plan (approved)`.
- **❌ Deny** changes nothing.
- **💬 Keep planning** (or any reply) plans again. A newer plan replaces the older card. From the moment you send a
  message the older card can't be approved, unless that message never runs ([#1822](https://github.com/littlebearapps/untether/issues/1822)).

After a switch to Safe or Ask before writes, Approve on an open card is refused and nothing is carried out
([#1962](https://github.com/littlebearapps/untether/issues/1962)).

`/planmode plan-auto` approves the plan for you and starts on it straight away, unless the chat is in a stricter mode by
then ([#1874](https://github.com/littlebearapps/untether/issues/1874)). `/planmode off` leaves Plan mode; the
next message switches the thread back to Codex's default mode. On exec, `/planmode on` says plan mode needs the
app-server transport (`off`, `clear` and `show` still work). If you switch a plan-mode chat back to exec, send `/new`.
See [Plan mode → Codex](plan-mode.md#codex-cli-plan-first).

### Questions

A question shows as option buttons plus **Other (type reply)**; tap an option or type your answer. Codex asks mostly in
Plan mode, but recent versions can ask in any mode and then wait. Your answer goes straight into the waiting run, even
if follow-ups are set to queue ([#1850](https://github.com/littlebearapps/untether/issues/1850)). If Codex doesn't wait, the
question is in its answer, and yours is the next message. Only the first four options get a button; the card says how
many more there are, and you can type one of those ([#1712](https://github.com/littlebearapps/untether/issues/1712)). A question Codex marks as secret is never echoed, logged or
shown on the progress message. To stop the buttons, turn off `/config` → **Questions**. If Codex
asks anyway, or asks in a cron or webhook run, it's told that nobody can answer: it carries on with its best judgement
and says in its answer what it asked and assumed ([#1882](https://github.com/littlebearapps/untether/issues/1882)).

On the exec transport, Codex can't be answered while it works. A run that has a question ends with it, and your reply is
the next message. Untether turns off Codex's `sleep_tool` feature for that. If Codex waits for the answer in another way,
Untether ends the run after about 15 seconds of waiting, and says so under the answer. Often it can't tell whether Codex
is waiting or still at work: Codex reports nothing while it thinks or writes, and from the second message of a session on
it doesn't report its timers either. Then the progress message shows the question, and Untether only ends the run after
15 minutes without a sign of work, so that no long answer is cut off. To answer sooner, send `/cancel`, then your reply:
the session is kept. A command or sub-agent that's still running is left to finish ([#1933](https://github.com/littlebearapps/untether/issues/1933)).

## Steer and live sessions

On app-server, a Codex run stays running after its answer. A follow-up goes into the same process as a new turn and
replies to its own message, so there's no fresh start or resume. The session closes by itself after about a minute
idle, at the four-hour cap, on `/cancel` or `/new`, when Untether restarts, or when you change the model, mode or
project; the next message then resumes the same thread. If Codex exits unexpectedly between turns you get
`⚠️ The Codex session ended unexpectedly`, and the next message resumes.

- **Steer.** `/steer <text>` sends a message into the turn that's running, and Codex picks it up at its next step
  (`↪️ Steered into the current run.`). Bare `/steer`, or `/config` → **↪️ Follow-up** → Steer, makes every
  follow-up steer. When Codex can't take a steer (no turn running, or a compaction turn), the message queues.
  See [Steer follow-ups](steer-follow-ups.md).
- **Turn it off.** `[watchdog] live_sessions = false` turns live sessions off for every engine; `transport = "exec"`
  turns them off for Codex.

On exec, every message is its own `codex exec` run and follow-ups queue. If Codex is working towards a goal, it keeps
starting turns by itself until the goal is done: each turn's answer arrives as its own message.

**Goals, on both transports.** `/cancel`, the Cancel button and Stop on an approval card stop the work and pause the goal, and the chat says so.
Your next message is answered without it. *carry on with the goal* does the goal's next step and then stops, because
Codex can't set its own goal going again ([#1994](https://github.com/littlebearapps/untether/issues/1994)). To have it run
through again, send `/new` and set the goal again.

`/cancel` also works when nothing is running: if a restart or a crash cut the goal off, Untether pauses it then, so that
your next message doesn't set it going again ([#1993](https://github.com/littlebearapps/untether/issues/1993)). Without a
`/cancel`, the goal goes on with your next message.

Switching the chat to a stricter mode, such as Safe, pauses a goal that is still working too. The turn at work ends in
the old mode. If you switch in the last moment of a turn, one more can still start in the old mode before the pause
([#1995](https://github.com/littlebearapps/untether/issues/1995)); send `/cancel` to stop at once.

## Context and compaction

On app-server, the progress header shows Codex's own context use, such as `41% ctx`, and a 🗜️ row appears when
Codex compacts the conversation. After the first compaction, the count follows in brackets: `41% ctx (2)`. It stays
with the thread and starts again after `/new`.

Send `/compact` to have Codex compact the thread now; Untether answers `🗜️ Context compacted (manual)`. With no Codex
session yet, it says there's nothing to compact and starts nothing. `/compact <text>` is an ordinary prompt.

Exec reports neither context use nor compactions, and `/compact` reaches the model as text.

## Models, reasoning and web search

- **Model.** `/model set <id>` sets the chat's model; `/model clear` goes back to your Codex config's model.
  With no model set, a resumed chat runs on that configured model too, even if the thread was started on another one.
  On exec, Untether reads that model from Codex about once an hour, which can add a second or two before a resumed
  message starts. If Codex can't say in time, the thread keeps its old model and the footer shows none ([#1747](https://github.com/littlebearapps/untether/issues/1747)).
- **Reasoning.** `/config` → **Reasoning** lists the levels the chat's model supports, with Codex's own description
  of each. Some models add `max` and `ultra` (Codex may start sub-agents), and GPT-6.3 Astra adds
  `persistent` (Codex keeps working on long tasks, so a run can go on for hours). See
  [Model & reasoning → Codex](model-reasoning.md#codex-reasoning).
- **Web search.** `/config` → **🌐 Web search** sets Codex default, Live or Off for the chat. Off stops only Codex's
  own search; a ChatGPT app connected to Codex may still reach the web.

## Usage and quota

`/usage` in a Codex chat shows your ChatGPT plan quota from Codex itself, at no token cost, on both transports: each
limit window with its reset time, credits and rate-limit resets. Codex reports no dollar cost, so `[cost_budget]`
never trips for it. See [Subscription usage → Codex](subscription-usage.md#codex).

## Scheduled runs

Cron and webhook runs have nobody to ask. They always run with Codex's `never` approval policy: a request that still
arrives is declined with a 🔒 row, a question gets an empty answer, and a Plan first run posts its plan with no card.
In a Safe or Ask before writes chat, a scheduled run is read-only and its answer says so; set
`permission_mode = "auto"` on the trigger if it needs to write. Scheduled runs never keep a live session. See
[Webhooks & cron](webhooks-and-cron.md).

## Not supported yet

- Approval cards, plan mode, questions, steer, live sessions, `/compact` and context % on the exec transport.
- Codex's own "clear context and implement" step after a plan.
- Other kinds of request from Codex (such as an MCP server asking for input): Untether declines them with one ⚠️
  row.
- Codex Cloud and remote app servers: `--cloud`, `--env`, `--remote` and `--remote-auth-token-env` are refused in
  `extra_args`, because Untether's approval policy and environment filter can't reach them. So is `--trust`: set
  `trust_level` in `~/.codex/config.toml` instead.
- A dollar cost per run.

The full comparison with other engines is in the
[engine compatibility matrix](../reference/runners/index.md#engine-compatibility).

## If something goes wrong

- [Codex: "… mode needs the app-server transport"](troubleshooting.md#codex-mode-needs-the-app-server-transport)
- [Codex runs read-only when I expected it to write](troubleshooting.md#codex-runs-read-only-when-i-expected-it-to-write)
- [Codex ignores my project's MCP servers or `.codex/config.toml`](troubleshooting.md#codex-ignores-my-projects-mcp-servers-or-codexconfigtoml)
- [Codex: a `⚠️` row in the progress message](troubleshooting.md#codex-a-row-in-the-progress-message)

Everything else is in [Troubleshooting](troubleshooting.md), and each message is listed in the
[error reference](../reference/errors.md).

## Configuration

All keys are optional.

=== "untether config"

    ```sh
    untether config set codex.transport "app-server"
    untether config set codex.extra_args '["-c", "notify=[]"]'
    ```

=== "toml"

    ```toml
    [codex]
    transport = "app-server"           # "exec" (default) or "app-server"
    extra_args = ["-c", "notify=[]"]   # the default; setting it replaces the default
    # profile = "work"                 # exec only: passed as --profile
    ```

The model, reasoning level, approval policy and web search are set per chat in `/config`, or in your own
`~/.codex/config.toml`. Full key reference: [Config reference](../reference/config.md#codex).

## Related

- [Switch engines](switch-engines.md) — directives and defaults
- [Interactive approval](interactive-approval.md#codex-cli-approval-policy) — approval policies in detail
- [Plan mode](plan-mode.md#codex-cli-plan-first) — Plan first across engines
- [Codex runner reference](../reference/runners/codex/runner.md) — transports, protocol, log events
