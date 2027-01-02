# Troubleshooting

Common issues and fixes for Untether. If your agent isn't responding, messages aren't arriving, or something looks off — start here.

## Quick diagnostics

Before diving into specific issues, run these two commands:

```sh
untether --debug    # start with debug logging → writes debug.log
untether doctor     # preflight check: token, chat, topics, file transfer, voice key
```

```
$ untether doctor
untether doctor
- telegram token: ok (@my_untether_bot)
- chat_id: ok (private (123456789))
- topics: ok (disabled)
- file transfer: ok (restricted to 1 user id(s))
- voice transcription: error (API key not set)
```

`untether doctor` exits with status 1 when any check reports `error`. It doesn't check engine CLIs: the startup message lists any that are `not installed`, `misconfigured` or `failed to load`.

<!-- TODO: capture screenshot -->
<!-- <img src="../assets/screenshots/doctor-output.jpg" alt="untether doctor output showing check results" width="360" loading="lazy" /> -->

## Bot fails to start: `allowed_user_ids is empty`

**Symptoms:** Untether exits at startup with `ConfigError: [transports.telegram] allowed_user_ids is empty …`.

This is the v0.35.3 ([#377](https://github.com/littlebearapps/untether/issues/377)) startup-block. Before v0.35.3 an empty allowlist was a silent insecure default — any Telegram user who knew the bot username could send commands. Fix by either:

- **Recommended**: populate the allowlist with your Telegram user ID(s):

    ```sh
    untether config set transports.telegram.allowed_user_ids "[<your_id>]"
    ```

    Get your ID with `untether chat-id`: it waits for you to send the bot a message, then prints `chat_id = …`. In a private chat with the bot, that number is your user ID.

- **Dev/demo escape hatch**: opt in to an open bot. Logged at INFO every boot so the deviation stays visible:

    ```toml title="~/.untether/untether.toml"
    [transports.telegram]
    allow_any_user = true
    ```

See [security.md](security.md#restrict-access) for the full discussion.

## Bot not responding

**Symptoms:** You send a message but the bot doesn't reply at all.

1. Check that Untether is running:
    - **Terminal**: Look at the terminal where you ran `untether` — is it still running?
    - **Linux (systemd)**: `systemctl --user status untether`
2. Verify your bot token: `untether doctor` will flag an invalid token
3. Check `allowed_user_ids` — only listed users can interact. As of v0.35.3, an empty list is rejected at startup unless `allow_any_user = true` is set ([#377](https://github.com/littlebearapps/untether/issues/377)).
4. In a group chat, check listen mode (`/listen`): if set to `mentions`, you must @mention the bot
5. Make sure you're messaging the correct bot (not a different one)

## Engine CLI not found

**Symptoms:** the startup message lists the engine under `not installed`, or a task sent to it gets `engine 'codex' is unavailable: codex not found on PATH` (or similar).

The engine CLI isn't on your PATH. Install the engine you need:

```sh
# Codex
npm install -g @openai/codex

# Claude Code
npm install -g @anthropic-ai/claude-code

# OpenCode (the 1.x CLI; 2.x isn't supported yet)
npm install -g opencode-ai@1

# Pi
npm install -g @earendil-works/pi-coding-agent

# Antigravity CLI (agy 1.3.1 or newer)
curl -fsSL https://antigravity.google/cli/install.sh | bash

# Gemini CLI — DEPRECATED, see below
npm install -g @google/gemini-cli

# Amp — DEPRECATED, see below
npm install -g @sourcegraph/amp
```

Verify with `which codex` (or `which claude`, `which agy`, etc.). If installed via `npm -g` but not found, check that npm's global bin directory is in your PATH. agy's installer puts it in `~/.local/bin`, which a systemd or launchd service's `PATH` often leaves out: Untether also looks for `~/.local/bin/agy`, and for an agy installed anywhere else, set `[antigravity] cmd` to its path (see [Antigravity shows as not installed](#antigravity-shows-as-not-installed)).

The startup message lists engines that are `not installed`, `misconfigured` or `failed to load`; `untether doctor` doesn't check engine CLIs.

## OpenCode says "isn't supported yet, so this run wasn't started"

**Symptoms:** An OpenCode run replies `🛑 OpenCode 2.x.y isn't supported yet, so this run wasn't started.` and nothing runs.

Untether drives the OpenCode **1.x** CLI (npm `opencode-ai`). OpenCode 2.x (npm `@opencode/cli`, whose binary is also called `opencode`) sends prompts to a shared background service outside Untether's environment allowlist, working directory, `/cancel` and stall watchdog, so Untether checks `opencode --version` before each run and refuses 2.x without starting anything ([#970](https://github.com/littlebearapps/untether/issues/970)). The chat's saved session is kept. Switch back to the 1.x CLI on that host:

```sh
npm uninstall -g @opencode/cli && npm install -g opencode-ai@1
```

The version is checked again whenever the `opencode` binary changes, so the next message runs normally — no restart needed. If the version can't be read, Untether logs `opencode.version.unknown` and runs anyway.

## Permission denied or auth errors

**Symptoms:** Engine starts but fails with authentication or permission errors.

- **Codex:** Run `codex` in a terminal and sign in with your ChatGPT account
- **Claude Code:** Run `claude auth login` (or `claude`, then `/login`) to authenticate. On macOS, credentials are stored in Keychain; on Linux, in `~/.claude/.credentials.json`
- **OpenCode:** Run `opencode` and authenticate with your chosen provider
- **Pi:** Run `pi` and log in with your provider
- **Antigravity CLI:** see [Antigravity says it isn't signed in](#antigravity-says-it-isnt-signed-in) — a Gemini API key or Enterprise sign-in is recommended over a Google account sign-in
- **Gemini CLI** (⚠️ deprecated): see below — individual Google accounts (free, Google AI Pro and Ultra) can no longer authenticate at all
- **Amp** (⚠️ deprecated): see below — `amp login` still works, but the client version is refused remotely

## My engine can't see an environment variable

**Symptoms:** a run fails with the engine's own "missing key" or auth error, an MCP server can't start or can't sign in, or a proxy or custom CA certificate is ignored, although the variable is set for Untether. Since v0.36.2 this can start after upgrading on Codex or OpenCode ([#1241](https://github.com/littlebearapps/untether/issues/1241)).

Untether passes only an [allowlist](security.md#engine-subprocess-env-allowlist) of variables to Claude Code, Pi, Antigravity, Codex and OpenCode. To see what it removed, look for the first run's log line (names only, never values):

```bash
journalctl --user -u untether -o cat | grep env_policy.dropped
```

Add each name the engine needs to `untether.toml`, then send the next message (no restart needed):

```toml
[security]
env_extra_allow = ["MY_PROVIDER_KEY"]
```

Typical cases: a Codex `model_providers.<id>.env_key`, an MCP server's `env_vars` or `bearer_token_env_var`, an `opencode.json` `{env:NAME}`, or a proxy for Claude, Pi or Antigravity (Codex and OpenCode get proxies and CA certificates already). The variable must also be in Untether's own environment (the service's `EnvironmentFile=`), not just your shell; see [Env for Codex and OpenCode](../reference/env-vars.md#env-codex-opencode).

## Why does my Gemini run stall, or my Amp run fail immediately?

Both engines are **deprecated** and currently non-functional on ordinary accounts.
They fail in two different ways.

Confirm by running the CLI directly — both exit non-zero:

```bash
gemini --output-format stream-json --prompt="say OK"   # exits 1
amp -x "say OK"                                        # exits 1
```

### Amp — fails fast with a version refusal

**Symptom:** the run ends in a few seconds as `error · amp`, with a `426` in the
message.

```
426 {"error":{"message":"This version of Amp is no longer supported.
     Run `amp update` to continue. ..."}}
```

Amp remotely refuses clients it considers out of date. `amp update` may restore
it, but Amp re-refuses on its own schedule, so this recurs. Untether does not
track that cadence.

Note `amp threads list` (and therefore `/threads`) is a **local** command that
does not hit the version gate — `/threads` can list threads normally while
`amp -x` is refused.

### Gemini — stalls instead of failing

**Symptom:** the progress message sits at `starting · gemini` and never advances.
Eventually the stall watchdog fires and you get
`⚠️ Auto-cancelled: this run stopped making progress…` — typically after about
half an hour.

Run standalone, `gemini` prints `IneligibleTierError: This client is no longer
supported for Gemini Code Assist for individuals` and exits 1. Spawned by
Untether, the subprocess instead **hangs** without exiting, so Untether sees no
events and no exit — hence the stall rather than an error message. Filed as
[#724](https://github.com/littlebearapps/untether/issues/724) and closed as
**won't fix**, because the engine is deprecated.

Gemini CLI reached **end-of-life for individual Google accounts (free, Google AI Pro and Ultra) on
18 June 2026** ([Google's announcement](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/)). There is no fix — migrate to
[Antigravity CLI](https://antigravity.google) (supported as its own `antigravity` engine, see
[Switch engines](switch-engines.md#antigravity-cli)) or use another supported engine. Enterprise / Google Cloud licences
may still work, but Untether no longer verifies this.

### What to do

Both engines are deprecated and no longer supported: they are still included,
but get no fixes, are excluded from testing, and may be removed in a future
release — see
[deprecated engines](https://github.com/littlebearapps/untether#deprecated-engines).
Switch to `claude`, `codex`, `opencode`, `pi` or `antigravity` via `/config → Engine & model`.

## Antigravity CLI

Antigravity (`agy`) runs headless: it can't ask for a sign-in mid-run, and it asks for approval only in **Ask me** mode through Untether's agy plugin. Untether turns each failure into one clear message. Setup is in [Switch engines](switch-engines.md#antigravity-cli), and the user guide is [Use Antigravity CLI](antigravity.md).

### Antigravity shows as not installed

**Symptoms:** the startup message's installed engines line lists `antigravity` under `not installed`, `/config` → **Engine & model** has no Antigravity button, `/agent set antigravity` lists it as not installed, or a message to it gets `engine 'antigravity' is unavailable: agy not found on PATH`.

Untether looks for `agy` on the `PATH` it runs with, then at `~/.local/bin/agy` (where agy's installer puts it). For an agy anywhere else, set `[antigravity] cmd` to its full path. A `cmd` that points at a missing file is reported as `… not found or not executable` instead. Restart Untether after installing agy or changing `cmd` so it looks again, then check the startup message. If Antigravity is your `default_engine`, Untether won't start at all until agy is found (`Default engine 'antigravity' unavailable: …`). The engine id is always `antigravity`: `/gemini` runs the deprecated Gemini CLI, not agy.

### Antigravity says it isn't signed in

**Symptoms:** `Antigravity CLI isn't signed in on this host — agy wanted a browser sign-in, which a bot can't complete.`

agy has no usable sign-in in Untether's environment. Pick one:

- **Gemini API key:** `"modelProvider": "gemini"` in `~/.gemini/antigravity-cli/settings.json` and `GEMINI_API_KEY` in the service environment (both are needed).
- **Enterprise:** `AGY_ADC_AUTH=true` with `GOOGLE_CLOUD_QUOTA_PROJECT` and `GOOGLE_CLOUD_LOCATION`.
- **Google account:** run `agy` in a terminal on the host as the same user and finish the sign-in. Read the [terms note](switch-engines.md#antigravity-cli) first.

If `agy` works in your terminal but not under Untether, the sign-in is probably in a desktop keyring the service can't reach: make sure `DBUS_SESSION_BUS_ADDRESS` is set in the service environment. Variables outside the [env allowlist](security.md#engine-subprocess-env-allowlist) (a proxy, for example) need `[security] env_extra_allow`.

### "Google is asking this account to verify itself or appeal a Terms of Service block"

Google has challenged or blocked the account's Antigravity access (Google's terms say a suspension doesn't affect the wider Google account). Run `agy` in a terminal on the host to see Google's appeal link. Untether doesn't retry. If several people drive one person's sign-in, stop: the terms forbid sharing an individual entitlement; see [Switch engines](switch-engines.md#antigravity-cli).

### Antigravity says it can't run shell commands after I switched to Full access

**Symptoms:** the footer says `full access`, but Antigravity still answers that shell commands need Full access, or won't delete or rename a file.

!!! warning "Send `/new`"
    agy keeps a conversation on the tools it started with. This conversation began in **Workspace**, so it keeps its no-shell tools. Send `/new`, then your message again: Full access applies from the next new conversation.

The `/config` toast says the same when you pick Full access (`Permission mode: full access — send /new if you're switching from Workspace or Plan first (not from Ask me)`). See [Permission mode](interactive-approval.md#antigravity-cli-permission-mode).

### Antigravity says a shell command needs Full access

The chat is in **Workspace** mode, which has no shell, web or MCP tools: the command doesn't run and Antigravity says so in plain words, with no ⚠️ notice. Workspace also can't delete or rename files (a "rename" is a copy; the original stays). Switch to **Full access** in `/config` → **Permission mode**, or to **Ask me** to approve each command from Telegram (needs [Untether's agy plugin](antigravity.md#telegram-questions-and-steer)), then send `/new`. For a cron, set `permission_mode = "full"` on the cron itself (a webhook also needs `allow_unsafe_permission_mode = true`).

### Antigravity was blocked from using a shell command or a file outside the project

**Symptoms:** a `⚠️ Blocked: …` row, and the reply ends with "headless runs can't ask for approval, so it stopped there. To allow it: /config → Permission mode → Full access, then /new."

- **A protected file or one outside the project.** Workspace only reaches the project, and agy protects some files inside it too (such as `.env`, `.git` and `.vscode`). Switch to **Full access** in `/config` → **Permission mode**, then send `/new`.
- **A shell command** (`⚠️ Blocked: shell command (RunCommand) — …`). Workspace conversations normally have no shell tool at all, so this means the conversation isn't on Untether's no-shell agent: it started in Full access, or the [agent file is unavailable](#antigravity-workspace-agent-file-unavailable). Send `/new` to get a clean Workspace conversation, or switch to Full access and send `/new`. When the conversation started in Full access, the notice itself says so and asks for `/new`. In these conversations an exact allow rule such as `command(git status)` in `permissions.allow` in agy's settings file also lets that one command through.

For a cron, set `permission_mode = "full"` on the cron itself (a webhook also needs `allow_unsafe_permission_mode = true`). See [Permission mode](interactive-approval.md#antigravity-cli-permission-mode).

### Antigravity Workspace agent file unavailable

**Symptoms:** the log has WARNING `antigravity.workspace_agent.unavailable` (with a `reason` and `path`), and Workspace turns end on `⚠️ Antigravity was blocked from using a shell command…` again.

Untether couldn't write its no-shell agent file, `~/.gemini/config/agents/untether-workspace/agent.md`, or that path is a symlink. The run still goes ahead in Workspace, but on agy's default agent, which tends to open with a shell command that agy then blocks. Check that `~/.gemini/config/agents`, its `untether-workspace` folder and `agent.md` are real paths (none of them a symlink) and that the Untether user can write there. Untether tries again on every Workspace run, so no restart is needed, but the warning is logged only once per cause until Untether restarts. Don't edit the file: Untether overwrites changes.

With `reason=project_agents`, the project defines its own agy agents or plugins (an `agents`, `agents.json`, `plugins` or `plugins.json` entry in one of its `.agents/` folders). agy picks agents by name, so Untether won't name its own agent in such a project, and Workspace runs there use agy's default agent: a shell attempt ends the turn with the blocked notice, as it did before the no-shell agent. `reason=project_unchecked` means the project's `.agents` is a symlink or couldn't be listed. `reason=user_agent` or `user_unchecked` means your own `~/.gemini/config/agents/` has a second `untether-workspace`, or something other than `agent.md` sits in Untether's folder there: remove it.

### Antigravity Ask me is refused

Ask me needs [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) on the host and checks it before every run; nothing runs when a check fails, and the reply says which. Until the plugin is installed, `/config` → **Permission mode** shows **🔒 Ask me — set up**, which opens the plugin's status page instead of switching mode.

- **"aren't set up on this host"**: run `untether agy-gate install` on the host. No restart is needed.
- **"aren't ready for this project"**: run `untether agy-gate status --project <folder>`. Common causes: `agy plugin disable untether-gate` was run (`agy plugin enable untether-gate`), the plugin is from another Untether version (`untether agy-gate install`), the plugin was edited since install (check what changed in `~/.gemini/config/plugins/untether-gate/`, then `untether agy-gate install --force`), or agy isn't signed in.
- **"isn't available in this project"**: the project contains Untether's own code or config (a checkout of Untether itself, or the folder holding `untether.toml`), or agy loads hooks, plugins, agents or MCP servers there that Untether doesn't manage. Those run their own commands without asking, so Ask me would promise something it can't keep. Use Workspace or Full access there, or remove that config. If you set that config up yourself, tap **🔓 Trust current config…** on the reply, check the list and tap **✅ Trust** (a group admin only) [#1032](https://github.com/littlebearapps/untether/issues/1032). If the reply says the config **can't be trusted**, agy also loads another `PreToolUse` hook or a custom agent with its own hooks (or `agy mcp list` failed, or agy's version couldn't be read: try again); remove that piece to use Ask me. **"changed since it was trusted"**: the trusted config, or agy's version, changed; check what changed and trust it again.

Cron and webhook runs only use Ask me when the cron itself sets `permission_mode = "ask"`; a chat's Ask me runs them as Workspace.

<!-- TODO: capture screenshot: antigravity-ask-me-refused — the plain reply to a message in an Ask me chat on a host without the plugin: "Ask me needs Telegram approvals, which aren't set up on this host. Run untether agy-gate install on the host …" ending "Nothing was run. Workspace and Full access still work here." -->
<!-- <img src="../assets/screenshots/antigravity-ask-me-refused.jpg" alt="Antigravity Ask me refused because Untether's agy plugin isn't installed on the host" width="360" loading="lazy" /> -->

### Antigravity questions or steer stopped working after an upgrade

**Symptoms:** a `⚠️ Untether's agy plugin (untether-gate) is from another Untether version …` row, questions are skipped, `/steer` queues instead, Ask me is refused and scheduled Antigravity runs are held.

The new Untether version changed the plugin's files, so the copy on the host no longer matches. Run `untether agy-gate install` on the host (no restart needed), then `untether agy-gate status` to check. This happens once after upgrading from a 0.36.1 pre-release (rc1 to rc3), and once after upgrading to v0.36.3, which installs plugin version 3 ([#1476](https://github.com/littlebearapps/untether/issues/1476)).

### Antigravity Ask me: no card for a shell command

If you switched a chat from Workspace or Plan first to Ask me, the conversation still runs on Untether's no-shell agent, so agy has no shell to ask about. Send `/new`. Switching between Ask me and Full access needs no `/new`.

### Antigravity Plan first: "This plan card has expired" or "A newer plan replaced this one"

Plan cards live in Untether's memory for 24 hours and only the newest card for a conversation can be approved. After a restart, or once Antigravity has written a newer plan, older cards no longer work. Once you've sent another message the card is on hold ("Antigravity is still working on your last message"); if no new plan comes, you can approve the earlier one. "The plan you approved wasn't carried out" means the conversation moved on, or the plan file changed, between your tap and the start of the run: nothing was changed, so approve the newer card or ask for a new plan. Send a message to get a fresh plan and use its card. If Antigravity answers without writing a plan, the answer ends with "no plan was written this time"; reply to keep planning.

### "That Antigravity conversation no longer exists"

agy didn't recognise the conversation being resumed (it was deleted, or belongs to another machine or user). Untether stops agy before it answers in a brand-new conversation, and clears the saved session when that is the one that's gone (a stale resume line you replied to leaves the chat's saved session alone, [#1052](https://github.com/littlebearapps/untether/issues/1052)). Send your message again to start fresh.

After `/continue` the message is `The conversation Antigravity had recorded for this project no longer exists, so nothing was resumed.` instead: agy's record of this project's last conversation pointed at one that has been deleted. Nothing is cleared, so a normal message carries on from the chat's own conversation (or starts a new one).

### "That model id isn't valid for Antigravity"

**Symptoms:** `🛑 That model id isn't valid for Antigravity, so nothing was started. A model id uses letters, digits and . _ - : / @ + only, with no spaces and no leading dash (for example gemini-4-hydrogen).`

Untether checks the model id before it starts agy and refuses one that agy could misread. Set a valid id with `/model set <id>` (run `agy models` on the host for the list) or go back to the default with `/model clear`. For a cron, fix its `model`. The same check on `[antigravity] model` in `untether.toml` is a config error at startup.

If the message is `🛑 That Antigravity conversation id isn't valid, so nothing was started.`, the resume line you replied to (or the saved session) doesn't hold a real conversation id: send `/new` and try again.

### "Effort … isn't available"

Antigravity models accept different effort levels. Open `/config` → **Effort**: it shows only the levels the chat's model takes. See [Antigravity effort](model-reasoning.md#antigravity-effort).

### "The engine CLI rejected a command-line flag"

The installed agy doesn't accept a flag this Untether version passes. agy updates itself often, so this usually means Untether is behind: update Untether, and report it if it persists.

### Antigravity says its quota or AI credits are used up

**Symptoms:** `This Antigravity quota is used up. /usage shows when each group resets; Untether won't retry.` or `Antigravity's AI credits balance is too low to continue.`

agy reported that a quota group (for example a 5-hour or weekly limit for a model group) or your AI credits ran out. Untether stops the run straight away and doesn't retry, and the chat's saved conversation is kept. Send `/usage` to see each group's use and reset time and your remaining credits, then wait for the reset, top up, or switch the chat to a model in another quota group with `/model set <id>`. Cost budgets don't help here: they count dollars, which Antigravity doesn't report. See [Usage and quota](antigravity.md#usage-and-quota).

### "Antigravity CLI … is older than 1.3.1"

Run `agy update` on the host. The next message works without a restart.

### Antigravity seems stuck after answering

**Symptoms:** `⏳ Antigravity is waiting for 1 background task (N min) — agy holds its answer until they finish.`

agy sends one answer per run and holds it until background commands it started have finished, which can take longer than 30 minutes. This isn't a stall. With [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) installed, agy tells Untether it is waiting and the run is left alone until the work ends, for up to 4 hours of silence. Without it, Untether stops waiting after about 31 minutes, and cancels a run that uses no CPU at about 57 minutes, so install the plugin if you start long background commands. `/cancel` stops the run and the background commands. A command that hangs in the foreground looks the same for up to about 31 minutes; after that the ordinary [stall warnings](#stall-warnings) apply.

### A scheduled Antigravity run was refused because its workspace config changed

**Symptoms:** a cron or webhook run replies `agy's workspace config changed since someone last ran Antigravity in this chat's project (…)`, or `Untether couldn't check agy's hooks, plugins and MCP servers …`.

agy runs its own hooks, plugins and MCP servers in every mode, so Untether won't let an unattended run execute config nobody has seen. The message names the files: check them on the host first if you didn't change them, because the next message sent in that chat runs with the changed config. That run shows a ⚠️ row listing the files, and the schedule works again from the next fire. An `/at` or `/loop` run doesn't release the hold. If the check itself can't finish, the message says why (for example too many files under `.agents/`, a config file that isn't plain JSON, an agent file whose front matter Untether can't read with certainty, or a hook command that is itself a variable). Scheduled runs then stay held until a check succeeds; a message sent in the chat still runs and shows a ⚠️ row, but doesn't release them. After upgrading to v0.36.1 you may see the "config changed" message once for a project whose agy config Untether now follows more fully; see [Upgrading to v0.36.1](update.md#upgrading-to-v0361).

If the message instead starts `Untether's agy plugin (untether-gate) isn't what Untether installed`, the change is to Untether's own agy plugin, whose hooks run in every agy session on the host. A message in the chat doesn't release this hold: every scheduled Antigravity run stays held until the plugin is restored. Check what changed in `~/.gemini/config/plugins/untether-gate/` if you didn't change it, then run the command the message names on the host (`untether agy-gate install --force`, or `untether agy-gate install` when only the version differs) ([#1078](https://github.com/littlebearapps/untether/issues/1078)).

### A scheduled Antigravity run says it couldn't read agy's tool-permission setting

**Symptoms:** a cron or webhook run replies `Untether couldn't read agy's tool-permission setting before this run (…), so this scheduled run is held.` In a run you started from the chat, the message is `Untether couldn't confirm agy's tool-permission setting: …`.

Before a Workspace run Untether asks agy for its own tool-permission setting (`agy -p /config`) and checks it again in agy's first event. A scheduled run is held when the first check fails or gives no value; a run from the chat goes ahead with a ⚠️ row on one check and is stopped only when both are missing. Nothing needs changing for a one-off: the next fire checks again (a failed check is remembered for five minutes). If it keeps happening, run `agy -p /config` on the host to see why it fails, and check for an Untether update. Full access runs aren't affected.

### Antigravity won't run Workspace because agy's own settings allow every tool

**Symptoms:** `agy's own settings change its permission checks (toolPermission: always-proceed), so Untether won't run Workspace mode`.

agy's settings file tells it to approve tools without asking, which would make "Workspace" mean something it doesn't say. Set `toolPermission` back to `request-review` in `~/.gemini/antigravity-cli/settings.json`, or pick Full access in `/config` if that is what you want.

### "Antigravity needs a project"

Antigravity edits files where it runs, so it is refused in a chat with no project. Bind one with `/ctx set <project>`, or use a chat or topic routed to a project.

A cron or webhook never uses its chat's project: add `project = "…"` to the trigger itself in `untether.toml`. Untether also logs a warning about it when the config loads (`trigger.cron.no_project`, `trigger.webhook.no_project`).

## Progress stuck on "starting"

**Symptoms:** The progress message shows "starting" but never updates.

1. The engine might be doing a slow first-time setup (repo indexing, dependency install). Wait 30-60 seconds.
2. If it persists, `/cancel` (reply to the progress message) and try a more specific prompt
3. Check `debug.log` — the engine may have errored silently
4. Verify the engine works standalone: run `codex "hello"` (or equivalent) directly in a terminal

## "⏳ Not enough free RAM to start this run yet, so it's on hold"

Free memory is below `[watchdog] prespawn_ram_block_mb` (plus a reserve for each run already going). Since v0.36.2 the prompt is held rather than refused: Untether checks every 15 s and starts it by itself once memory frees up, for up to 5 minutes. `/cancel` drops it. If memory doesn't free in time, the run is refused and the reply quotes your prompt so you can send it again. Idle live sessions count towards the limit; close ones you don't need with `/new` or `/cancel` in their chat.

## Engine hangs in headless mode

**Symptoms:** The engine starts but produces no output, eventually triggering stall warnings. This used to happen when an engine needed user input (approval or question) but had no terminal to display it. Current Codex and OpenCode headless modes decide on their own instead of waiting (see below), so if one hangs, check the stall diagnostics and your MCP servers.

### Codex: approval hang

`codex exec` (Untether's default Codex transport) never waits for terminal approval, so an approval hang is not expected on any recent Codex CLI. Untether v0.36.0+ no longer passes `--ask-for-approval` at all; the Codex **safe** policy picks the read-only sandbox instead (`--sandbox read-only`, with `-c approval_policy="never"`). If Codex still stalls, check the stall diagnostics and your MCP servers.

With `transport = "app-server"`, Ask me and Ask before writes do wait: Codex's requests show as approval cards in Telegram, and a card waiting for your tap is an expected wait, not a stall. See [Interactive approval](interactive-approval.md).

### Codex: `invalid value 'untrusted'` / `is no longer supported; remove this setting`

- `error: invalid value 'untrusted' for '--ask-for-approval'` (rc=2, every run in a chat set to **Safe**): Untether before v0.36.0 passed `--ask-for-approval untrusted`, which codex-cli 0.149.0+ removed. **Fix:** upgrade Untether ([#830](https://github.com/littlebearapps/untether/issues/830)), or switch the chat to **Full auto** in `/config` → Approval policy until you can.
- `approval_policy = "untrusted" is no longer supported; remove this setting` (every Codex run, Full auto included): your own `~/.codex/config.toml` (or a `--profile` file) sets the retired value. **Fix:** remove the `approval_policy = "untrusted"` line. Untether's error hint names this case.
- A `sandbox_mode` and `default_permissions` conflict is possible if `[engines.codex] extra_args` sets `-c default_permissions=…` while the chat is in **Safe** (Safe sets the sandbox itself). Drop the `-c default_permissions` override, or use Full auto.

### Codex: a `⚠️` row in the progress message

A progress row such as `⚠️ Codex is ignoring …` is a non-fatal warning from Codex (for example a key in `~/.codex/config.toml` it doesn't recognise), not a failed step; the run carries on. Codex emits each config warning twice, and Untether shows it once ([#987](https://github.com/littlebearapps/untether/issues/987)). To make it go away, fix or remove the setting it names.

### Codex ignores my project's MCP servers or `.codex/config.toml`

Since codex-cli 0.169.0, Codex loads a project's `.codex/` folder (project config, MCP servers, hooks and rules) only when the project is **trusted**. In an untrusted project it skips them, says so only on stderr, and the run otherwise succeeds. Untether shows this as a `⚠️ Codex skipped this project's .codex/ settings …` row on the progress message and logs `codex.project_config_untrusted` ([#1240](https://github.com/littlebearapps/untether/issues/1240)).

**Fix:** trust the project yourself, either by adding it to `~/.codex/config.toml`:

```toml
[projects."/path/to/repo-root"]
trust_level = "trusted"
```

or by running `codex` in that folder once and accepting its "Trust this folder?" prompt. Codex keys trust on the project root (the nearest `.git`), not the subfolder. Untether never trusts a project for you: it doesn't pass `--trust`, and refuses it in `[engines.codex] extra_args` ([#1040](https://github.com/littlebearapps/untether/issues/1040)). See the official [project config](https://developers.openai.com/codex/config-advanced) and [`projects.<path>.trust_level`](https://developers.openai.com/codex/config-reference) docs.

### Codex: "… mode needs the app-server transport"

**Symptoms:** a Codex run is refused before it starts with `🛑 Codex's Ask me mode needs the app-server transport.` (or Ask before writes, Auto-review, Plan first).

These approval policies only work over `codex app-server`, and the install still uses the default `codex exec` (see [Use Codex → Exec or app-server](codex.md#exec-or-app-server)). Either add `transport = "app-server"` under `[engines.codex]` (it hot-reloads), or pick **Full auto** or **Safe** in `/config` → Approval policy. The chat's session is kept either way. On exec, `/planmode on` and a bare `/steer` give the same pointer.

### Codex runs read-only when I expected it to write

Codex on app-server runs read-only, with a `⚠️` row saying why, in these cases:

- **The project isn't trusted in `~/.codex/config.toml`.** Full auto, Ask me and Auto-review keep a writable sandbox only in projects Codex lists as trusted, because a writable run would make Codex trust the project, and Untether never trusts projects for you. Codex looks up an entry for the working folder, then for its git repo root, and no parent folders: a nested repo, a linked worktree (a run on an `@branch`), a submodule or a folder whose entry has no `trust_level` counts as untrusted. Add `[projects."<repo root>"] trust_level = "trusted"`, for an `@branch` with the worktree's own folder (`git worktree list` shows it), also when the project itself is trusted (see [above](#codex-ignores-my-projects-mcp-servers-or-codexconfigtoml)).
- **You switched from Safe or Ask before writes to Full auto on the same session.** On app-server the next run writes again. On exec a resumed run can't change its sandbox, so a `⚠️` row tells you to send `/new`.
- **A cron or webhook run in a Safe or Ask before writes chat.** Nobody is there to approve writes, so the run stays read-only and its final says so once (`🔒 unattended … · read-only`). Set `permission_mode = "auto"` on the trigger if it should write.

### "⚠️ The Codex session ended unexpectedly"

On the app-server transport a Codex session stays open between messages. If its process dies while idle (killed, out of memory, a crash), you get this notice. Your next message resumes the same Codex thread in a new process, so nothing needs doing unless it keeps happening; then check the host's memory and `journalctl` for the cause.

### OpenCode: unsupported event warning

If OpenCode emits a JSONL event type that Untether doesn't recognise (e.g. a `question` or `permission` event from a newer OpenCode version), Untether v0.35.0+ shows a visible warning in Telegram: "opencode emitted unsupported event: {type}". In older versions, these events were silently dropped, leaving the user with no feedback until the stall watchdog fired.

If you see this warning, check for an Untether update that adds support for the new event type. `opencode run` never waits for you: it denies the `question`, `plan_enter` and `plan_exit` tools and auto-rejects any permission your OpenCode rules set to `ask`, so this should be rare — it most likely indicates an OpenCode protocol change.

### OpenCode: a tool fails with a permission rejection

`opencode run` (the headless mode Untether runs) **auto-rejects** a tool call that your OpenCode permission rules resolve to `ask` — it does not approve it, and there are no Telegram buttons for OpenCode. The run shows the tool as failed with OpenCode's rejection text. **Fix:** change that rule to `allow` in your OpenCode config for the tools you want to run unattended. See [OpenCode runner → Permissions in `opencode run`](../reference/runners/opencode/runner.md#permissions-in-opencode-run).

## Stall warnings

**Symptoms:** Telegram shows "⏳ No progress for X min — session may be stuck" or "⏳ MCP tool running: server-name (X min)".

The stall watchdog monitors engine subprocesses for periods of inactivity (no JSONL events on stdout). Thresholds vary by context:

| Context | Threshold | Example |
|---------|-----------|---------|
| Normal (thinking/generation) | 5 min | Model is generating a response |
| Local tool running (Bash, Read, etc.) | 10 min | Long test suite or build |
| MCP tool running | 15 min | External API call (Cloudflare, GitHub, web search) |
| Child processes / subagents running | 15 min (`subagent_timeout`) | `⏳ Waiting for child processes (…)` or `⏳ Child processes idle (…)`. On Claude Code, MCP servers aren't counted, and a running command is named instead: `⏳ Bash command still running (15 min)` |
| Engine process stopped (`kill -STOP`, state `T`) or blocked on I/O (state `D`) | 5 min (10 min while a tool runs) | `⏳ Engine process is stopped (N min) — something on the host paused it` or `⏳ Engine process is waiting on disk or network (N min)` (the state letter is in the logs, [#1439](https://github.com/littlebearapps/untether/issues/1439)) |
| Pending user approval / question | 10 min after the oldest one still waiting was asked, whatever else the run does, then every 30 min | `⏳ Waiting for your approval to use Write (N min) — tap Approve or Deny above. The session is paused, not stuck.` |

The pending-approval reminder names what it's waiting for: a question reads "⏳ Waiting for your answer" (with the question underneath) and a plan reads "⏳ Waiting for you to approve the plan". On Antigravity it also says what happens at the deadline: a request is denied, and a question goes unanswered, once it has waited 15 minutes (set `[antigravity] approval_timeout_s` for less, or `untether agy-gate install --wait-s` for more). The reminder is removed once you answer, and a later reminder replaces the earlier one.

While Antigravity holds its answer for a background command, the stall warning is replaced by a `⏳ Antigravity is waiting for 1 background task …` line and the run isn't auto-cancelled; see [Antigravity seems stuck after answering](#antigravity-seems-stuck-after-answering).

For Codex, OpenCode and Pi, a child process only earns the 15 min threshold while the process tree is using CPU: Codex's npm wrapper and OpenCode's MCP servers are always there, so an idle engine falls back to 5 min ([#953](https://github.com/littlebearapps/untether/issues/953)).

A stall warning is removed within about 30 seconds of the run doing something again, and when the run ends ([#1779](https://github.com/littlebearapps/untether/issues/1779)).

**If the warning says "Engine process is stopped"**, the engine process itself has been suspended — for example by `kill -STOP` or a debugger — and won't produce anything until it is resumed. Resume it with `kill -CONT <pid>` or `/cancel` the run. A stopped engine never gets the longer child-process threshold. **"Engine process is waiting on disk or network"** means it is waiting on the disk or a network filesystem.

**If the warning names an MCP tool** (e.g. "MCP tool running: cloudflare-observability"), the process is likely waiting on a slow external API. This is usually not a real stall — wait for it to complete or `/cancel` if it's taking too long.

**If the warning says "MCP tool may be hung"**, the MCP tool has been running with no new events for an extended period (3+ stall checks with a frozen event buffer). This usually means the MCP server is stuck in an internal retry loop. Use `/cancel` and retry with a more targeted prompt.

**If the warning says "CPU active, no new events"**, the process is using CPU but hasn't produced any new JSONL events for 3+ stall checks. This can happen when Claude Code is stuck in a long API call, extended thinking, or an internal retry loop. Use `/cancel` if the silence persists.

**If the warning says "Bash command still running (X min)"**, Claude Code is waiting for a long-running tool subprocess (benchmark, build, test suite). This warning fires once when the tool exceeds the threshold (10 min by default). While the child process is actively consuming CPU, repeat warnings are suppressed — you won't see the same message every 3 minutes. If the child process stops consuming CPU, warnings resume with "tool may be stuck".

**If the warning says "X tool may be stuck (N min, no CPU activity)"**, the tool subprocess has stopped consuming CPU, suggesting it may be genuinely stuck (e.g. a hung `curl`, a network timeout, a deadlock). Use `/cancel` and resume, asking Claude to skip the hung command.

**If the warning says "session may be stuck"**, the process may genuinely be stalled. Check:

1. Look at the diagnostics in the message — CPU active, TCP connections, RSS
2. If CPU is active and TCP connections exist, the process is likely still working
3. If CPU is idle and no TCP connections, the process may be truly stuck — use `/cancel`

**Tuning:** The tool, MCP and child-process thresholds are configurable via `[watchdog]` in `untether.toml` (the 5 min base and the approval reminders are fixed). Use `tool_timeout` to increase the initial threshold for local tools (default 10 min), `mcp_tool_timeout` for MCP tools (default 15 min), and `subagent_timeout` for child processes and subagents (default 15 min). See the [config reference](../reference/config.md#watchdog).

**Expected waits don't warn.** A Claude rate-limit rejection, an API retry back-off and a live session waiting between turns for background work are all silent by design, so no stall warning fires for them (see the next section, and *Messages arrive after the run finished* below). A live session's idle hold is reported separately as `peak_live_idle_seconds` in the `session.summary` log line, not as `peak_idle_seconds` ([#787](https://github.com/littlebearapps/untether/issues/787)).

## Rate-limit and API-retry notes (Claude)

**Symptoms:** The progress message shows one of these lines:

| Note | Meaning |
|---|---|
| `⚠️ 5h limit 85% used — resets 17:30` | Heads-up only. Your subscription window is nearly used up; the run keeps going. Shown at most once per window ([#790](https://github.com/littlebearapps/untether/issues/790)). |
| `⏳ Rate limited until 17:30 (~30 min)` | Claude Code reported the limit as reached and extra usage isn't covering it. Untether treats the wait as expected until the reset time, so no stall warning fires. |
| `⛔ Fable limit reached — may not clear on a timer; switch with /model or manage usage credits on claude.ai` | A cap that needs action rather than a wait: a model allowance (e.g. Fable), used-up usage credits (`Usage credits used up`), a monthly spend limit (`Monthly spend limit reached`) or a team budget (`Team budget reached`). There is no countdown; switch model with `/model`, or manage usage credits on claude.ai ([#701](https://github.com/littlebearapps/untether/issues/701), [#922](https://github.com/littlebearapps/untether/issues/922)). |
| `🔁 API error 529 (overloaded) — retrying in 8s (attempt 2/10)` | Anthropic's API returned a retryable error and Claude Code is backing off before retrying. The line updates in place for each attempt ([#792](https://github.com/littlebearapps/untether/issues/792)). |

Before v0.36.0 Untether misread Claude Code's routine usage snapshots and showed a brief `Rate limited` note every few minutes on healthy sessions. That no longer happens: routine snapshots are recorded but not shown.

Once a limit is hit, background tasks that finish afterwards don't each push the same limit error: the repeats fold into the first error message as a counter (`🔔 +2 more background wake-ups hit the same limit`, [#890](https://github.com/littlebearapps/untether/issues/890)). A failed later turn of a live session shows `live turn N` with that turn's own cost, and the whole session's spend labelled `session cost:` ([#889](https://github.com/littlebearapps/untether/issues/889)).

## Claude Code hangs after an MCP tool_result

**Symptoms:** Claude Code goes silent immediately after an MCP tool returns — the `tool_result` arrives in the JSONL stream but the assistant never responds. Ring buffer fills with `user`/`tool_result` events and stays there. Often hits Cloudflare's remote MCP servers via `mcp-remote`.

Root cause is upstream — [claude-code#39700](https://github.com/anthropics/claude-code/issues/39700) combined with undici's idle-body timeout in `mcp-remote` ([punkpeye/mcp-remote#226](https://github.com/punkpeye/mcp-remote/issues/226)) — but Untether ships an opt-in detector plus a tiered workaround ([#322](https://github.com/littlebearapps/untether/issues/322)).

Enable in `~/.untether/untether.toml`:

```toml
[watchdog]
detect_stuck_after_tool_result = true
```

On detection (default 5 min after `tool_result` arrives with no assistant follow-up), Untether logs `progress_edits.stuck_after_tool_result`, SIGTERMs any `mcp-remote` / `@modelcontextprotocol` adapter children to force the SSE reader to error out, and finally cancels the run if the engine stays silent for another 60 seconds. Tune via `stuck_after_tool_result_timeout` and `stuck_after_tool_result_recovery_delay`. See the [config reference](../reference/config.md#watchdog).

## Claude Code exits without finishing (auto-continue)

**Symptoms:** Claude Code exits after receiving tool results without processing them. You see `🔁 Auto-resuming session after upstream Claude Code event` in the chat (with ` (attempt N)` on later retries), or the session ends prematurely with no final answer.

This is an upstream Claude Code bug ([#34142](https://github.com/anthropics/claude-code/issues/34142), [#30333](https://github.com/anthropics/claude-code/issues/30333)). Untether detects it automatically and resumes the session.

**How it works:** Normal sessions end with `last_event_type=result`. When Claude Code exits with `last_event_type=user` (tool results sent but never processed), Untether posts the `🔁 Auto-resuming session …` notice and resumes the session.

**If auto-continue keeps firing:**

1. Check if the upstream bug is fixed in a newer Claude Code version: `npm i -g @anthropic-ai/claude-code@latest`
2. Disable auto-continue if it causes issues: set `enabled = false` in `[auto_continue]`
3. Increase max retries if a single retry isn't enough: set `max_retries = 2` (max 3)

**Auto-continue is suppressed for signal deaths** (rc=143/SIGTERM, rc=137/SIGKILL) to prevent death spirals under memory pressure. See the [config reference](../reference/config.md#auto_continue).

## "Stream idle timeout - partial response received" (Claude)

**Symptoms:** Claude Code fails with `API Error: Stream idle timeout - partial response received` mid-run, with a Type-A or Type-B classification appended to the failure message.

The error message is classified inline ([#438](https://github.com/littlebearapps/untether/issues/438)) so you don't have to guess which mitigation applies:

* **Type-A (mid-generation stall)** — `num_turns ≥ 1 && duration_api_ms > 0`. Anthropic SSE went silent partway through a generation. Common on long opus 4.7 1M plan-mode runs. **Mitigation:** raise `[watchdog] claude_stream_idle_timeout_ms` to ride out longer silences.
  ```toml
  [watchdog]
  claude_stream_idle_timeout_ms = 600000   # 10 min (default 300000 / 5 min; max 1800000 / 30 min)
  ```
  Shell-set `CLAUDE_STREAM_IDLE_TIMEOUT_MS` still wins.
* **Type-B (cold-start zero-byte stall)** — `num_turns ≤ 1 && duration_api_ms == 0`. The connection opened and went silent before Anthropic produced any tokens. This is an upstream API outage, **not** a watchdog miscalibration — raising the timeout will not help. Wait it out, retry, or check the [Anthropic status page](https://status.anthropic.com).

**Auto-retry (opt-in, since v0.35.4):** a Type-A stall can now auto-resume the session instead of surfacing a terminal error ([#572](https://github.com/littlebearapps/untether/issues/572)). It's off by default:

```toml
[watchdog]
stream_idle_auto_retry = true    # resume Type-A stalls automatically (🔁 notice)
stream_idle_max_retries = 1      # attempt cap, 1–3
```

Type-B (cold-start zero-byte) is **never** retried — retrying just hammers a down API. Cost-budget caps and signal-death suppression still apply to a retried run, so it can't spiral under memory pressure or blow a daily budget.

## Claude session looks alive 30+ min after the final message

**Symptoms:** Claude has clearly finished the turn (you can see the final answer in Telegram), but the session metadata indicates it's still running. The bidirectional Claude CLI is sitting idle holding stdin open.

!!! note "v0.36.0 and later"
    With live sessions on (the default), a session that stays open after its answer is usually doing background work, and it closes itself about a minute after that work ends. See [Messages arrive after the run finished](#messages-arrive-after-the-run-finished). The post-result watchdog settings below apply when `[watchdog] live_sessions = false`.

The post-result idle watchdog ([#333](https://github.com/littlebearapps/untether/issues/333)) closes the gap: every successful `result` event arms `[watchdog] post_result_idle_timeout` (default 600s / 10 min, range 30s–1h). Once the deadline passes the runner closes stdin and the CLI exits cleanly (rc=0). The footer also shows a `✓ turn complete` marker on every successful turn so you have an immediate visual confirmation that the turn has ended even if the process is still alive briefly.

**To disable the timer entirely** (Claude CLI handles its own exit):

```toml
[watchdog]
post_result_idle_enabled = false
```

**To shorten the timeout** for impatient deployments:

```toml
[watchdog]
post_result_idle_timeout = 60   # 1 minute
```

If a button-click `control_response` is mid-flight when the deadline arrives, the timer re-arms instead of closing — preventing orphaned approvals. Look for `claude.post_result_idle.armed`, `claude.post_result_idle.deferred` and `claude.post_result_idle.closing_stdin` in the logs to confirm the watchdog's behaviour. The every-30-s `claude.post_result_idle.tick` heartbeat is INFO only while the timer is armed or an approval is pending; otherwise it is DEBUG (start with `untether --debug` to see it).

When the watchdog actually closes stdin, Untether also sends one (and only one) Telegram closing message: `✓ turn complete · session closed after Nm idle`. While the watchdog is running, stall warnings are suppressed (`progress_edits.stall_post_result_suppressed`) so you don't get noise during the legitimate idle window — genuinely-frozen post-result sessions still warn via the frozen-ring escalation.

## A reply arrived late, or "The reply couldn't be sent to Telegram"

**Symptoms:** a run's answer turns up a while after the run finished (as a reply to your message), or the progress message ends with `⚠️ The reply couldn't be sent to Telegram. Reply here to ask for it again.`

Since v0.36.2, when sending the final answer certainly failed (the connection was refused, by Telegram or by your proxy, or Telegram returned a 5xx error), the progress message shows that notice for now, and Untether keeps the answer and sends it again once Telegram answers, or after a restart, in place of the notice ([#1207](https://github.com/littlebearapps/untether/issues/1207)). After 5 attempts or 24 hours it gives up and the notice stays. A timeout or a refusal is never re-sent, because the reply might already have arrived: then the card reads `⚠️ Telegram didn't confirm that the reply arrived …`. Either way, reply to the message to ask for the answer again. Logs: `final.pending_saved`, `final.redelivered`, `final.redelivery_abandoned`.

## "Skipped an event from … that was too long to read"

**Symptoms:** a ⚠️ row on the progress card. The run carries on.

The engine sent a single event of more than 10 MB, usually a tool result with large images or a big PDF in it. The engine itself still has the content; only Untether skipped it, so that step may keep its running mark. If the engine sent its whole answer that way, ask it to repeat the answer. The log has the event's type and size: `runner.jsonl.line_too_long` ([#907](https://github.com/littlebearapps/untether/issues/907)).

## Messages too long or truncated

**Symptoms:** The bot's response is cut off or split across multiple messages.

Telegram messages have a 4096-character limit. Untether handles this automatically:

- **Split mode** (default): Long responses are split across multiple messages (~3500 chars each)
- **Trim mode**: Single message, truncated to fit

To change:

=== "untether config"

    ```sh
    untether config set transports.telegram.message_overflow "trim"
    ```

=== "toml"

    ```toml title="~/.untether/untether.toml"
    [transports.telegram]
    message_overflow = "trim"    # or "split" (default)
    ```

## Voice transcription not working

**Symptoms:** Sending a voice note doesn't start a run, or you get a transcription error.

**Text or a recording?** A message with a play button is a recording and needs a transcription service. Words without a play button are text and need nothing: Untether runs them like a typed message.

### I see the words while I record, but Untether still needs a transcription service

You sent the recording. Telegram shows the words on your screen, but only the audio reaches Untether, and a bot can't ask Telegram to transcribe it. Send the words as text instead: see [Dictation](voice-notes.md#dictation-no-provider-needed) for the steps.

### The transcription service's limit is used up

The reply says so and, if the service names a time, when voice notes should work again. The limit belongs to the account, so every bot and host with the same key shares it. Until then, dictate and send as text, or type. The service's full answer is in the log as `openai.transcribe.error`.

### Voice notes fail in another way

1. Check that voice transcription is enabled:

    ```toml
    [transports.telegram]
    voice_transcription = true
    ```

2. Make sure an API key is set: `voice_transcription_api_key`, or `OPENAI_API_KEY` in the environment (voice transcription uses the OpenAI transcription API by default)
3. Check the voice note size — default max is 10 MiB (`voice_max_bytes`)
4. If using a custom transcription server, verify `voice_transcription_base_url` is reachable
5. **Since v0.35.4**, a `voice_transcription_base_url` that resolves to a private/loopback address (e.g. a self-hosted Whisper on `localhost`, `10.x`, or `192.168.x`) is **rejected by the SSRF guard** ([#381](https://github.com/littlebearapps/untether/issues/381)). Opt the endpoint back in with its CIDR range:

    ```toml
    [transports.telegram]
    voice_transcription_url_allowlist = ["127.0.0.0/8"]   # or your private range
    ```

    Since v0.36.0 ([#679](https://github.com/littlebearapps/untether/issues/679)) the voice note reply names the blocked host and the exact entry to add (for example ``voice transcription endpoint `localhost` is blocked by the SSRF guard …``), and the log shows `voice.base_url.ssrf_blocked` with `host`, `blocked_addresses` and `suggested_allowlist`. The same problem is logged at startup and after a hot-reload as `voice.base_url.not_permitted` (WARNING); `voice.base_url.permitted` confirms a fix. A reply saying the endpoint "could not be resolved" means a DNS failure, not the SSRF guard: check the hostname in `voice_transcription_base_url`.

Run `untether doctor` to check the voice API key. It doesn't check the transcription endpoint yet; use the startup log line above for that.

## File transfer blocked

**Symptoms:** `/file put` or `/file get` fails, or dropped documents aren't saved.

1. Check that file transfer is enabled:

    ```toml
    [transports.telegram.files]
    enabled = true
    ```

2. Check `deny_globs` — files matching these patterns are blocked. The defaults cover `.git/**`, `.env` and `.env.*` files, `.envrc`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, SSH keys, `.ssh/**`, `.netrc`, `.npmrc`, `.pypirc`, `.dev.vars`, `.aws/credentials`, `credentials.json`, `.git-credentials` and `.pgpass` at any depth, including the project root, whatever their case (see [Security → File transfer deny globs](security.md#file-transfer-deny-globs)). The reply names the rule that matched, for example ``path denied by rule: `**/.env.*` ``. Since v0.36.0 a project-root `.env.example` matches too ([#831](https://github.com/littlebearapps/untether/issues/831)).
3. A symlink is checked at the path it points to as well, so `cfg.txt → .env` is refused, and the reply adds `(resolves to …)` ([#390](https://github.com/littlebearapps/untether/issues/390))
4. In group chats, file transfer requires admin or creator status (unless `files.allowed_user_ids` is set)
5. A file whose name is over 255 bytes is refused with `file name is too long.` before anything is downloaded ([#1578](https://github.com/littlebearapps/untether/issues/1578)); rename it and send it again
6. Check the `uploads_dir` path exists relative to the project root

## `/browse` says "No project directory for this chat"

Since v0.36.0 `/browse` only works in a chat bound to a project (`chat_id` under `[projects.<alias>]`), or when `default_project` is set in `untether.toml`. It used to fall back to the process working directory, which under systemd is your home directory ([#389](https://github.com/littlebearapps/untether/issues/389)). Bind the chat, set `default_project`, or point the chat at a project with `/ctx set <project>`. Hidden paths and paths matching `deny_globs` are refused with a short reply such as `Hidden paths can't be browsed.` — see [Browse files](browse-files.md#limits-and-filtering).

## Topics not appearing

**Symptoms:** `/topic` doesn't work, or topics aren't binding to projects.

1. Topics require a **forum-enabled supergroup** (not a private chat or regular group)
2. The bot must be **admin with "Manage Topics" permission**
3. Topics must be enabled in config:

    ```toml
    [transports.telegram.topics]
    enabled = true
    scope = "auto"    # or "main", "projects", "all"
    ```

4. Run `untether doctor` — it checks topic permissions

## Webhook not receiving events

**Symptoms:** Webhooks are configured but never fire.

1. Check that triggers are enabled: `[triggers] enabled = true`
2. Verify the server is running: `curl http://127.0.0.1:9876/health` (adjust host/port)
3. **Port already in use?** As of [#320](https://github.com/littlebearapps/untether/issues/320), a port conflict degrades gracefully — the rest of the bot (polling, commands, crons) stays up, but webhook delivery is disabled. Look for `triggers.server.bind_failed` in the log (`journalctl --user -u untether \| grep bind_failed`); the entry includes the occupied port and a `fix` suggestion. Free the port or set `[triggers.server] port = <N>` in `untether.toml`.
4. Check auth — if using HMAC, the sending service must sign requests with the same secret
5. Check `event_filter` — if set, only matching event types are processed
6. Check firewall rules if the webhook server is behind NAT
7. Look at `debug.log` for incoming request logs
8. **A cron fired but no run started?** Each trigger first posts a `⏰ Scheduled: cron:<id>` (or `⚡ Trigger: webhook:<id>`) message. If Telegram can't be reached, Untether retries that send after 5 s and 30 s (`triggers.dispatch.send_retry`) and only then gives up (`triggers.dispatch.send_failed`) ([#758](https://github.com/littlebearapps/untether/issues/758)).
9. **Ran on the wrong engine?** A cron or webhook with a `project` and no `engine` runs on that project's default engine since v0.36.0; before, it used the global default ([#862](https://github.com/littlebearapps/untether/issues/862)). Set `engine` on the trigger to pin it.
10. **The sender gets `429`?** Past the failed-auth budget, a request with a wrong credential gets `429` (`triggers.webhook.auth_failed_over_limit`); a correct one is still accepted, so fix the sender's secret ([#1596](https://github.com/littlebearapps/untether/issues/1596)).
11. **An `auth = "none"` webhook stays refused after you made the server private?** Removing `[triggers.server] exposed = true` needs a restart ([#1585](https://github.com/littlebearapps/untether/issues/1585)).
12. **A `file_write` or upload webhook is refused?** Since v0.36.3 webhook writes refuse agent config, shell start-up files, Untether's config and secret files, and a payload value can't add a subpath; point the webhook at another path ([#1584](https://github.com/littlebearapps/untether/issues/1584)). See [Triggers reference](../reference/triggers/triggers.md).

## Config change didn't take effect

**Symptoms:** You edited `untether.toml` but the change doesn't seem to apply.

1. **Check `watch_config`:** Hot-reload requires `watch_config = true` in the top-level config. Without it, changes only apply on restart.
2. **Hot-reloadable settings** apply immediately: `voice_transcription`, `[files]`, `allowed_user_ids`, `show_resume_line`, `followup_mode`, trigger crons/webhooks/auth/timezones, plus `[progress]`, `[footer]` and most `[watchdog]` keys on the next run — see the full list in [Operations → Config hot-reload](operations.md#config-hot-reload). Some `[watchdog]` keys (`post_result_bg_max_hold`, `bg_hold_rearm_on_progress`, `bg_hold_declared_waits`, `rearm_plan_mode`) are read when a Claude session starts, so an already-open session keeps the old value until it closes.
3. **Restart-only settings** require `/restart` or `systemctl restart`: `bot_token`, `chat_id`, `session_mode`, the `[transports.telegram.topics]` table, `message_overflow`, `triggers.enabled` (off to on), `triggers.server.host`/`port`/`rate_limit`/`max_body_bytes`. Editing one of the Telegram keys or `triggers.enabled` in a running bot sends one Telegram `⚠️ Restart required` notice to every project chat plus any `allowed_user_ids` admin DM ([#318](https://github.com/littlebearapps/untether/issues/318)) so you won't silently keep running on the stale value. An edit that hot-reloads is confirmed more quietly: the `♻️ Hot-reloaded` notice goes only to the `allowed_user_ids` admin DMs (the main `chat_id` when there are none) and to chats with a run in progress, not to idle project chats ([#1030](https://github.com/littlebearapps/untether/issues/1030)).
4. Check the log for `config.reload.applied` (success), `config.reload.transport_config_changed restart_required=True` (restart needed), or `config.reload.applied_notify.sent` (the Telegram notice; `targets` lists each `[chat_id, thread_id]` it went to).

## /at delay not firing

**Symptoms:** You scheduled `/at 30m Check the build` but the prompt never runs.

- Pending `/at` delays are held in memory — they are **lost on restart**. If Untether restarted after you scheduled, the delay was cancelled.
- `/cancel` (not as a reply, with no run in progress) cancels pending delays and loops together and says how many: `❌ cancelled 1 pending /at run and 2 active loops.` A Claude session that is only idling after its answer is closed on the way. If it replies `nothing running in this chat.` (or `nothing running in this chat — closed the idle session.`), there were none to cancel.
- Minimum duration: 60 seconds. Maximum: 24 hours. Values outside this range are rejected.
- Per-chat cap: 20 pending delays. The 21st is rejected with an error message.

## A message still runs after /cancel

**Symptoms:** `/cancel` said it stopped something, or that nothing was running, and one of your messages ran anyway.

Two rare cases are known. Once the card of that message appears, reply `/cancel` to it.

- **The first message of a new conversation, while Untether adds a git worktree for its branch.** The chat says "nothing running", then the run starts ([#1996](https://github.com/littlebearapps/untether/issues/1996)).
- **Two messages waiting at once.** `/cancel` may stop only the older one ([#1997](https://github.com/littlebearapps/untether/issues/1997)).

## Session not resuming

**Symptoms:** Sending a follow-up message starts a new session instead of continuing.

- **Chat mode** (`session_mode = "chat"`): Just send another message — it auto-resumes. Use `/new` to start fresh.
- **Stateless mode** (`session_mode = "stateless"`): You must **reply** to a message that contains a resume token. Plain messages start new sessions.
- If a resumed run fails and its error card ends with `ℹ️ The saved session couldn't be resumed, so it was cleared — your next message starts a new session.`, the saved session couldn't be found (Codex `no rollout found`, OpenCode `Session not found`, Pi `No session found`) or, for Claude, the run ended with no turns. Just send your message again. For Codex, OpenCode and Pi, a resumed run that fails for an unrelated reason (a bad `/model`, a missing API key) keeps the saved session, so fix the cause and carry on in the same conversation ([#952](https://github.com/littlebearapps/untether/issues/952)). A resume line that names some other session (an old one you replied to) never clears the chat's saved session: that run just fails, and your next plain message carries on in the saved session ([#1052](https://github.com/littlebearapps/untether/issues/1052)). Its error card says `This chat's saved session isn't affected` and has no resume line of its own, so replying to it carries on too ([#1070](https://github.com/littlebearapps/untether/issues/1070)).
- If resume fails silently, the previous session may be **poisoned** by an upstream turn-state bug (a resume that returns 0 turns / an empty answer). Untether detects this, quarantines that session so it is never resumed again, and automatically re-sends your message on a **fresh** session — you'll see a short notice that it did so ([#631](https://github.com/littlebearapps/untether/issues/631), [#632](https://github.com/littlebearapps/untether/issues/632)). A session force-killed after delivering its result is quarantined proactively, so your *next* message diverts fresh before any empty result appears. Since v0.36.0 sessions normally close gracefully, so this fresh-session divert is rare, and an idle session that is merely slow to exit is no longer quarantined ([#791](https://github.com/littlebearapps/untether/issues/791)).

## Follow-up message says it's "queued"

**Symptoms:** You send a follow-up (or voice note) and it shows a `queued` notice instead of running immediately.

A follow-up waits for the current Claude turn to finish; it isn't mixed into a turn that's still running. Since v0.36.0, if the session is still open (for example, background tasks are running after the reply), the message goes into **that same session** as soon as the turn ends, usually within seconds, even while the background tasks keep going ([#776](https://github.com/littlebearapps/untether/issues/776), [#647](https://github.com/littlebearapps/untether/issues/647)). If the session is sitting idle between turns, the message goes in straight away and its card shows no queued note ([#1154](https://github.com/littlebearapps/untether/issues/1154)); when it has to wait behind a turn that hasn't started yet, the notice reads `⏳ Queued — sent as soon as Claude's current turn ends (background tasks keep running).` ([#781](https://github.com/littlebearapps/untether/issues/781)). With `[watchdog] live_sessions = false` the follow-up really does wait for the background work, and the notice says `⏳ Queued behind the previous run's N background task(s) — starts when they finish …` instead. If you see `⚠️ The session ended before this message ran — please send it again`, the session closed before your message started; resend it. If a queue is genuinely stuck, `/cancel` and resend.

Editing a queued message has no effect: the text you first sent still runs. Cancel it from its queued card and send a new one; one waiting for the chat's first run has no card yet ([#1784](https://github.com/littlebearapps/untether/issues/1784)).

Codex on the app-server transport and Antigravity with `[antigravity] live_sessions = true` keep their session open between messages too, so a follow-up sent while they're idle goes straight in. To mix a message into a turn that's still running, use `/steer` (see [Steer follow-ups](steer-follow-ups.md)). A message that names a session id (a typed or quoted resume line) last run from another chat or topic always queues, with a notice, and runs as its own resume once that session's process has closed ([#1591](https://github.com/littlebearapps/untether/issues/1591)).

## Messages arrive after the run finished (🔔 / 📡 / ⏰)

**Symptoms:** After Claude's answer, more messages appear on their own: `🔔 Background task finished — …`, `📡 Monitor — …`, `⏰ Scheduled wake-up`, or `🪝 Hook feedback`.

This is expected since v0.36.0. When Claude starts a background task, a subagent, a `Monitor` or a `ScheduleWakeup` and ends its turn, Untether keeps the session open. Claude then carries on by itself when the work finishes, and each of those turns is delivered as its own message. Before v0.36.0 these turns ran with nothing shown in Telegram. Monitor updates arrive silently (no notification); the others notify, once per finished task ([#785](https://github.com/littlebearapps/untether/issues/785)). Approval buttons work inside these turns as normal ([#776](https://github.com/littlebearapps/untether/issues/776)). `🪝 Hook feedback` is a Claude Code hook that ran in the background (for example a commit review) reporting back; the session is held open while such a hook runs, up to `[watchdog] async_hook_max_hold` ([#812](https://github.com/littlebearapps/untether/issues/812)). Short replies to finished background tasks may be folded into the background status message instead of arriving separately — see [Verbose progress → Background tasks](verbose-progress.md#background-tasks-claude).

The session stays open while background work is live, until it has shown no activity for 30 minutes (`[watchdog] post_result_bg_max_hold`) or has been open for 4 hours in total (`[watchdog] live_session_max_s`, see [Session closed after 4 hours](#session-closed-after-4-hours-and-the-next-message-started-fresh)). Activity means a turn, a background agent's progress (every tool call it makes, including one long-running command), or new output from a background command. A working agent is therefore not stopped at 30 minutes, but a silent `sleep` or a stuck agent is — unless Claude gave the background command a longer `timeout` or a scheduled wake-up is pending: the session then stays open until that time (at most 2 hours / 1 hour; `[watchdog] bg_hold_declared_waits`, [#872](https://github.com/littlebearapps/untether/issues/872)). With no background work the session closes about a minute after the reply. When it closes over running tasks you get a notice naming them, such as `⏳ Closing session — 1 background task still running with no progress for 30 min: … Stopping it.` Once the session has stopped, a quiet follow-up tells you what happens next. `↩️ Reply to continue in the same session.` means a reply resumes the same conversation. The `⚠️ … your next message starts a fresh session` warning means the session didn't stop cleanly, so Claude won't remember that run, and partial work may be left in the working tree. `/cancel`, changing settings (`/planmode`, model, or the project/branch with `/ctx set` / `/ctx clear`, [#996](https://github.com/littlebearapps/untether/issues/996)) and Untether restarts close the session the same way, with a notice. If the session's process is killed from outside Untether while it waits (`kill`, the out-of-memory killer, a crash), you get one notice replying to the message that started the work, such as `⚠️ The Claude session ended unexpectedly (terminated by SIGTERM / exit 143) — 2 background tasks were stopped: …`, followed by the same "reply to continue" or "fresh session" line, and the background status message ends `⏹️ … stopped (session ended unexpectedly)` ([#1001](https://github.com/littlebearapps/untether/issues/1001)). To go back to the old turn-based hold, set `[watchdog] bg_hold_rearm_on_progress = false` ([#829](https://github.com/littlebearapps/untether/issues/829)).

To turn this off and get the pre-v0.36.0 behaviour back (stop at the first answer), set `live_sessions = false` under `[watchdog]`.

## Session closed after 4 hours and the next message started fresh

**Symptoms:** After a long Claude session — often one where background agents kept reporting back by themselves — you see `⏳ Closing session — 2 background tasks still running at the session time limit: … Stopping them.` (or `⏳ Closing session — it reached the session time limit (4 h) and the turn in progress didn't finish in time. Stopping it.`), then either `↩️ Reply to continue in the same session.` or `⚠️ The session didn't stop cleanly, so your next message starts a fresh session (Claude won't remember this run). Partial work may be left in the working tree.` The background status message ends `⏹️ … stopped (session time limit reached)`.

Every open Claude session has an absolute time limit, `[watchdog] live_session_max_s` (default `14400`, 4 hours). It's a backstop against a session that never ends, such as an endless `Monitor`. The clock starts when the session's Claude process starts (usually your first message) and isn't reset by follow-ups or by `🔔 Background task finished` turns, so a session kept busy by background agents reaches the limit even if you only sent one message. There's no warning before it.

What happens at the limit depends on what's running:

- **Nothing running** (Claude had answered and no background work was live): the session closes cleanly and your next message continues it, with a fresh 4-hour clock.
- **Claude is in the middle of a reply:** Untether waits for that reply to finish (up to 30 more minutes) and closes the session straight after it, so the reply isn't lost. Only a reply still running after those 30 minutes is stopped; the error message then says Untether closed the session at its time limit.
- **Background tasks still running after Claude's reply:** they're stopped. When Claude Code shuts down cleanly, which is the usual case, you see `↩️ Reply to continue in the same session.` and your next message picks up where it left off. If it doesn't shut down cleanly you see the `⚠️` warning and the next message starts a fresh session.

Before v0.36.1 the limit stopped a reply in mid-flight, always started a fresh session when background tasks were running, and could show a misleading "The session could not be loaded … Send /new" hint ([#887](https://github.com/littlebearapps/untether/issues/887)). You never need `/new` after this limit unless you want a fresh start.

A session that closes by itself between tasks (about a minute after the last background work ends) resumes on your next message with a fresh clock, so the limit mostly affects workflows that keep background agents running back to back for hours.

**What to do:**

- **Raise the limit** for long background-agent workflows (up to 24 hours):

    ```toml
    [watchdog]
    live_session_max_s = 43200   # 12 hours; range 600–86400
    ```

    It's read each time a session starts, so the next new session uses it without a restart. A session that's already open keeps the limit it started with.

- **Reply to continue.** The stopped background tasks don't restart by themselves, so tell Claude what was running (for example, "the T8 background agent was stopped at the session limit — check its changes and carry on").
- **After a fresh start** (the `⚠️` warning), check `git status` for partial work the stopped tasks left behind, and tell Claude where it was up to (for example, "the T8 background agent was stopped at the session limit — check its changes and carry on").

## "Asked for auto mode — Claude Code is running default"

**Symptoms:** The progress message shows `⚠️ Asked for auto mode — Claude Code is running default (auto mode isn't available for this model); approvals will be requested`, and Approve / Deny buttons appear in a chat set to **Auto**.

Claude Code's auto mode needs a model that supports it and must not be turned off in Claude Code's settings (`permissions.disableAutoMode`) or by a gateway. Where it isn't available, Claude Code silently starts in its prompting `default` mode instead. Since v0.36.0 Untether notices, shows this line, logs `claude.permission_mode.mismatch`, and sends each permission request to Telegram rather than approving it unseen ([#751](https://github.com/littlebearapps/untether/issues/751)); since v0.36.3 that includes shell commands and file edits ([#1577](https://github.com/littlebearapps/untether/issues/1577)). Switch to a model that supports auto mode (Opus 4.6+, Sonnet 4.6+, Fable 5), or pick a different mode with `/planmode`.

## A cron or webhook run stopped with a plan, or shows `🔒 unattended … denied`

**Symptoms:** A scheduled or webhook-started Claude run ends with a plan or a short report instead of doing the work, and its final carries a line like `🔒 unattended (cron:<id>) · denied Write ×2 — nobody to approve`.

Since v0.36.0 an unattended run never waits on an approval nobody can tap ([#835](https://github.com/littlebearapps/untether/issues/835)). Anything it would have asked about (a tool its mode asks about, a plan approval, a question) is denied straight away and logged as `permission.unattended_deny`. A cron with no `permission_mode` takes the chat's `/planmode` and then `[engines.claude] permission_mode`, so a cron that lands on `plan` stops at the plan. Set an explicit `permission_mode` (`plan-auto`, `auto` or `bypassPermissions`) on every Claude cron that should act on its own; a webhook follows its chat's `/planmode`, except that it never inherits `bypassPermissions`: it runs in `default` instead ([#1142](https://github.com/littlebearapps/untether/issues/1142)). The startup message lists the crons that will hit this (`unattended approvals (auto-denied): …`). To carry on by hand, reply to the run's message: the reply runs in an attended session with normal buttons. See [Webhooks and cron](webhooks-and-cron.md).

Antigravity Ask me crons deny the same way. A Codex trigger never asks: in a Safe or Ask before writes chat it runs read-only and says so once (`🔒 unattended … · read-only`); set `permission_mode = "auto"` on the trigger if it should write.

A `⚠️ Trigger safety` notice in your admin DM is different: it lists `agent_run` webhooks that rely on defaults that change when `webhook_defaults = "strict"` becomes the default in v0.37.0. See [Webhooks and cron → Webhook safe defaults](webhooks-and-cron.md).

## "Scheduled run … was stopped by a restart and won't be retried"

A cron or webhook run was still working when Untether restarted. Nobody sent it, so nobody is asked to send it again: a repeating cron runs at its next slot, and a webhook fires again only when its sender calls it. A chat with a person's run in it keeps the usual "send your message again" wording.

## "🛡️ safeguards stopped a response"

**Symptoms:** A run shows a `🛡️ … safeguards stopped a response · retried once` row (or `switched to <model>` / `not retried`), and the final carries a matching footer line.

Anthropic's safeguards stopped one of Claude's responses. Claude Code may retry once or switch to a fallback model; Untether reports which happened ([#814](https://github.com/littlebearapps/untether/issues/814)). The first time a session hits one, the footer links to guidance. If nothing was retried and no answer came back, the final explains that instead of showing an empty error. Rephrasing the request usually helps.

## "⚠️ Config file permissions" warning

**Symptoms:** at startup (or after a config reload) Telegram shows `⚠️ Config file permissions: other users on this host may be able to read:` with a list of what it found and the `chmod` commands, and the log has WARNING `config.file_permissions`.

The notice lists only what applies. Either your `untether.toml` holds the bot token or a webhook secret and other local users can read it, its folder or a `untether.toml.bak*` backup ([#1219](https://github.com/littlebearapps/untether/issues/1219)), or, from v0.36.3, the state files beside it (`*.json`) or their folder, whether or not the config holds a secret ([#1595](https://github.com/littlebearapps/untether/issues/1595)). A file inside a folder that shuts everyone else out isn't reported, and Untether tightens its own state files at startup ([#1710](https://github.com/littlebearapps/untether/issues/1710)). Run the `chmod` commands in the notice (usually `chmod 700 ~/.untether` and `chmod 600` on the files). Untether writes the files it saves owner-only from v0.36.2. To keep secrets out of the file altogether, see [Security → Protect your bot token](security.md#protect-your-bot-token).

## Tapping an old approval button

**Symptoms:** A button tap shows a short popup instead of doing anything.

| Popup | Meaning |
|---|---|
| `Already answered — <what the first tap did>` | Someone already answered this request. Nothing more is sent to Claude Code and nothing is posted in the chat ([#685](https://github.com/littlebearapps/untether/issues/685), [#945](https://github.com/littlebearapps/untether/issues/945)). |
| `No longer needed` | The engine withdrew the request (for example the turn ended) ([#684](https://github.com/littlebearapps/untether/issues/684)). |
| `This request has expired` | A newer request replaced it, or Untether no longer knows about it (for example after a restart). Requests no longer time out after 5 minutes ([#844](https://github.com/littlebearapps/untether/issues/844)). |

A tap that lands while a request is being withdrawn is answered with `⏹️ Claude Code withdrew this request — nothing to answer.` (or Codex or Antigravity, whichever asked)

## An engine "failed to load" after editing `extra_args`

**Symptoms:** The startup message lists an engine under `failed to load:`, chats using it reply that the engine is unavailable, or Untether won't start at all.

Since v0.36.0 `[engines.claude]` / `[engines.codex]` `extra_args` may not carry flags that bypass approvals or the sandbox (`--dangerously-skip-permissions`, `--allowedTools`, `--yolo`, `--sandbox danger-full-access`, …) or flags Untether manages itself ([#209](https://github.com/littlebearapps/untether/issues/209)). v0.36.2 also refuses Codex's `--trust` (it would save project trust for every chat), `--remote` / `--remote-auth-token-env` (the turn would run on another app server) and `--cloud` / `--env` (the session would open on Codex Cloud), since Untether's permission modes can't apply there. The error names the flag. Remove it, or use the dedicated key (`allowed_tools`, `permission_mode`). See [Security → Engine CLI flags](security.md#engine-cli-flags-extra_args).

An engine listed under `misconfigured:` has some other invalid setting in its table. Since v0.36.2 it is disabled until you fix it, instead of running on its defaults (which dropped restrictive settings such as `extra_args = ["-s", "read-only"]`). The log line `setup.warning` names the problem.

## "⚠️ Saved settings were reset"

Untether couldn't read one of its state files (damaged, or written by a newer version), so it moved the file aside and started that file fresh. Since v0.36.2 the admins get this DM with the backup path and a `mv` command to restore it. Until you restore it, the settings it held (for chat settings: each chat's permission mode, engine and `/ctx` binding) are back to their defaults. If a newer Untether wrote the file, upgrade before restoring.

## "🗑️ Dropped N messages sent just before /new"

Messages that arrive within about a second of each other are merged into one prompt. If a `/cancel`, `/new` or `/continue` lands in that window, the waiting messages are dropped rather than run in the wrong session, and Untether says so ([#807](https://github.com/littlebearapps/untether/issues/807)). Send them again if you still need them. See [Chat sessions → Sending several messages quickly](chat-sessions.md#sending-several-messages-quickly).

## "/continue wasn't started: the message you sent just before it didn't change this topic's project"

You sent a `/<project>` in a forum topic and `/continue` right behind it, but the topic couldn't be switched. The reply to your first message says why: only group admins can change a topic's project, or the message named two projects, for example. Nothing was run in the old project ([#1949](https://github.com/littlebearapps/untether/issues/1949)). Send `/continue` again to go on in the topic's current project, or `/continue /<project> …` to run in the other one without switching the topic.

Any other message sent right behind the `/<project>` gets *This message wasn't handled: the one you sent just before it didn't change this topic's project.* for the same reason ([#1959](https://github.com/littlebearapps/untether/issues/1959)). Send it again to go on in the topic's current project.

## Claude Code plugin interference

**Symptoms:** Agent completes successfully but the response is about "hooks", "context docs", or "false positive" instead of the content you actually asked for. The run shows `done` with a short answer that doesn't match your request.

This happens when Claude Code plugins with **Stop hooks** consume the final response. In a terminal, the user can scroll up to see earlier output. In Telegram, only the final message is visible — so if a Stop hook causes Claude to address hook concerns in its last turn, the actual content is replaced.

From v0.36.2 Untether keeps that content: when a Stop hook continues the turn, the final shows the answer Claude wrote before the hook, then the follow-up ([#1375](https://github.com/littlebearapps/untether/issues/1375); log `claude.stop_hook.answer_kept`). If your final still loses its content, check that `[watchdog] hold_for_async_hooks` is not set to `false` (it also turns on the hook events this needs). The steps below remove the follow-up as well.

**Affected plugins:** Any Claude Code plugin that uses `"decision": "block"` in a Stop hook. The most common example is [PitchDocs](https://github.com/littlebearapps/lba-plugins) context-guard, which nudges Claude to update AI context docs when structural files change.

**Fix:**

1. **Update the plugin** — PitchDocs v1.20+ checks for `$UNTETHER_SESSION` and automatically skips blocking Stop hooks in Telegram sessions. Run `/pitchdocs:context-guard install` in your project to update the hooks.

2. **Verify `UNTETHER_SESSION` is set** — Untether v0.34.4+ sets `UNTETHER_SESSION=1` in the Claude runner subprocess environment. If you're on an older version, upgrade: `pipx upgrade untether`

3. **For custom plugins** — add this to your Stop hook script:

    ```bash
    [ -n "${UNTETHER_SESSION:-}" ] && echo '{}' && exit 0
    ```

This is not a security concern — `UNTETHER_SESSION` is a simple signal variable that tells plugins the session is running via Telegram. See the [interference audit](../audits/pitchdocs-context-guard-interference.md) for a detailed case study.

## Cost budget alerts

**Symptoms:** A `🛑 … exceeded … budget` line (or a `🛑 budget` / `⚠️ 73%` suffix on the `💰` cost line) on a final message.

Budgets are checked when a result arrives, so on their own they alert rather than stop runs. With `auto_cancel = true` (**Stop at limit**) new runs are refused once the daily budget is reached (`🛑 Daily budget reached …`, with a **Run anyway** button) and a live session ends after the reply that passes the per-run budget (`🛑 Stopped: …`); see [Stop at limit](cost-budgets.md#stop-at-limit). Nothing budget-related cuts a reply mid-stream: a run stopped mid-stream was cancelled by something else (`/cancel`, the stall watchdog, a restart).

1. Check your budget settings:

    ```toml
    [cost_budget]
    enabled = true
    max_cost_per_run = 2.00      # USD per run
    max_cost_per_day = 20.00     # USD per day
    warn_at_pct = 70             # early warning threshold
    ```

2. Daily budgets reset at midnight in the server's local time zone. The day's total survives restarts (`daily_cost.json` next to `untether.toml`)
3. To temporarily bypass: set `enabled = false` or increase the limits
4. Check today's spend with `/health` (`today's API cost`); `/usage` shows Claude subscription usage, not spend

## Group chat: bot ignoring messages

**Symptoms:** Bot works in private chat but ignores messages in a group.

1. Check **listen mode**: the default is `all`, but a chat or topic may have been set to `mentions`. Send `/listen` to check, or `/listen all` to respond to everything. (`/trigger` still works as a deprecated alias from v0.35.3 onward.)
2. Check **bot privacy mode** in BotFather: send `/setprivacy` to @BotFather and select your bot. Set to "Disable" so the bot can see all messages (not just commands and @mentions).
3. Check `allowed_user_ids` — group members not in the list are ignored. (As of v0.35.3 the list is required at startup unless `allow_any_user = true` is set — see [security.md](security.md#restrict-access).)
4. If using topics, make sure the bot has "Manage Topics" permission.
5. A command addressed to another bot (`/cancel@other_bot`) is ignored on purpose; use this bot's name or a bare command ([#1590](https://github.com/littlebearapps/untether/issues/1590)).

## macOS and Linux credential differences

| Platform | Claude Code credentials | Path |
|----------|-------------------|------|
| Linux | Plain-text JSON file | `~/.claude/.credentials.json` |
| macOS | macOS Keychain | Entry: `Claude Code-credentials` |

For `/usage` and the opt-in subscription-usage footer (the only things that read them), Untether checks both locations automatically. If you've recently changed platforms or reinstalled, run `claude auth login` to refresh credentials.

## Using debug mode

Start Untether with `--debug` for full diagnostic logging:

```sh
untether --debug
```

This writes to `debug.log` in the current directory. The log includes:

- Engine JSONL events (every line the subprocess emits)
- Telegram API requests and responses
- Rendered message content
- Error tracebacks

Include `debug.log` when reporting issues on [GitHub](https://github.com/littlebearapps/untether/issues).

## Using untether doctor

Run `untether doctor` for a preflight check of your Telegram setup:

```sh
untether doctor
```

It checks:

- Telegram bot token (connects and fetches the bot's name)
- Chat ID (the bot can fetch the chat)
- Topics configuration (supergroup, topics enabled, bot is an admin)
- File transfer (enabled, and whether it's restricted to `allowed_user_ids`)
- Voice transcription (an API key is set; the endpoint isn't contacted)

```
$ untether doctor
untether doctor
- telegram token: ok (@my_untether_bot)
- chat_id: ok (supergroup (-1001234567890))
- topics: ok (scope=main)
- file transfer: ok (restricted to 1 user id(s))
- voice transcription: ok (OPENAI_API_KEY set)
```

There's no summary line: any `error` row makes the command exit with status 1. Engine CLIs aren't checked; the startup message lists engines that are `not installed`, `misconfigured` or `failed to load`.

<!-- TODO: capture screenshot -->
<!-- <img src="../assets/screenshots/doctor-all-passing.jpg" alt="untether doctor with all checks passing" width="360" loading="lazy" /> -->

## Checking logs

=== "Terminal (all platforms)"

    Untether logs to the terminal by default. For detailed logs:

    ```sh
    untether --debug    # writes debug.log in current directory
    ```

=== "Linux (systemd)"

    ```sh
    journalctl --user -u untether -f       # live logs
    journalctl --user -u untether -n 100   # last 100 lines
    journalctl --user -u untether -b       # since last boot
    ```

Look for `handle.worker_failed`, `handle.runner_failed`, or `config.read.toml_error` entries.

### Key log events

| Event | Level | Meaning |
|-------|-------|---------|
| `handle.worker_failed` | ERROR | Engine run crashed |
| `handle.runner_failed` | ERROR | Runner subprocess failed |
| `config.read.toml_error` | ERROR | Config file couldn't be parsed |
| `footer_settings.load_failed` | WARNING | Footer config fell back to defaults |
| `watchdog_settings.load_failed` | WARNING | Watchdog config fell back to defaults |
| `auto_continue_settings.load_failed` | WARNING | Auto-continue config fell back to defaults |
| `preamble_settings.load_failed` | WARNING | Preamble config fell back to defaults |
| `outline_cleanup.delete_failed` | WARNING | Stale plan outline message couldn't be deleted |
| `handle.engine_resolved` | INFO | Engine and CWD successfully resolved for a run |
| `file_transfer.saved` | INFO | File uploaded and written to disk |
| `file_transfer.reused` | INFO | An upload was byte-for-byte identical to a file already saved, so nothing was written ([#1031](https://github.com/littlebearapps/untether/issues/1031)) |
| `file_transfer.denied` | WARNING | File transfer refused for this user (not allowlisted, not a group admin) |
| `command.admin_required` | WARNING | A settings change in a group (`/config`, `/planmode` or `/verbose`) was refused: the sender isn't a group admin (`reason=not_admin`), Telegram couldn't confirm their role (`lookup_failed`) or the sender is unknown (`no_sender`). Carries `chat_id` and `sender_id` ([#1042](https://github.com/littlebearapps/untether/issues/1042)) |
| `file_transfer.path_denied` | INFO | Path refused by a deny glob or hidden-path rule (WARNING when a symlink was involved) |
| `browse.path_denied` | INFO | `/browse` refused a hidden or deny-globbed path |
| `claude.permission_mode.mismatch` | WARNING | Claude Code started in a different permission mode from the one requested |
| `trigger.unattended_approval_risk` | WARNING | A cron or webhook will run in a mode that asks for approval — those requests will be denied (`outcome=denied`) |
| `permission.unattended_deny` | WARNING | An unattended (cron / webhook) Claude run denied a request nobody could approve — set the trigger's `permission_mode` ([#835](https://github.com/littlebearapps/untether/issues/835)) |
| `cost.run_outlier` | WARNING | A single run cost more than `[cost_budget] warn_run_above_usd` (default $20) |
| `message.dropped` | DEBUG | Message from unrecognised chat silently dropped |
| `cost_budget.exceeded` | ERROR | Run or daily cost exceeded budget |
| `cost_budget.run_blocked` | WARNING | Stop at limit refused a new run (`scope=per_day`; `trigger` names a skipped cron/webhook) |
| `cost_budget.run_anyway` | WARNING | Someone tapped **Run anyway** past the daily budget |
| `cost_budget.run_stopped` | WARNING | Stop at limit ended a live session after the reply that passed the budget (`scope=per_run` or `per_day`) |
| `callback.not_originator` / `ask_user_question.not_originator` | WARNING | With `approval_originator_only = true`, someone other than the run's originator tried to answer an approval or question ([#388](https://github.com/littlebearapps/untether/issues/388)) |
| `opencode.version.unsupported` | ERROR | The installed OpenCode CLI is 2.x; the run was refused before starting ([#970](https://github.com/littlebearapps/untether/issues/970)) |
| `antigravity.version.unsupported` | ERROR | The installed agy is older than 1.3.1; the run was refused before starting ([#976](https://github.com/littlebearapps/untether/issues/976)) |
| `antigravity.gate.precheck_failed` | WARNING | An Ask me run was refused: Untether's agy plugin isn't ready for the project (`reason=missing`, `edited`, `outdated`, `disabled`, `not_listed`, …), the project holds agy config Untether doesn't manage (`foreign_config`) or Untether's own code (`self_protect`) ([#980](https://github.com/littlebearapps/untether/issues/980)); `trust=<reason>` says why a foreign set couldn't be trusted ([#1032](https://github.com/littlebearapps/untether/issues/1032)) |
| `antigravity.config_trust_offered` | INFO | A foreign-config refusal carried the Trust button (`fp` = short digest, `paths`, `groups`) [#1032](https://github.com/littlebearapps/untether/issues/1032) |
| `antigravity.config_trusted` | INFO | A chat admin tapped ✅ Trust (`chat_id`, `sender_id`, `root`, `fp`) [#1032](https://github.com/littlebearapps/untether/issues/1032) |
| `antigravity.config_trust_used` | INFO | An Ask me run went ahead on a trust record (`fp`) [#1032](https://github.com/littlebearapps/untether/issues/1032) |
| `antigravity.config_trust_stale` | WARNING | This chat's trust record no longer matches (`was`, `now`, `untrustable`); the run was refused with a new offer if it can be trusted [#1032](https://github.com/littlebearapps/untether/issues/1032) |
| `antigravity.config_trust_revoked` | INFO / WARNING | A trust record was removed: `reason=user` (an admin tapped 🔒 Revoke trust in `/config`; INFO, or WARNING when the removal couldn't be saved), `changed_during_run` or `recheck_failed` (the post-run re-scan; always WARNING) [#1032](https://github.com/littlebearapps/untether/issues/1032) [#1693](https://github.com/littlebearapps/untether/issues/1693) |
| `antigravity.gate.plugin_changed` | WARNING | The plugin folder `~/.gemini/config/plugins/untether-gate/` no longer matches what Untether installed; questions and steer are off and scheduled agy runs are held |
| `antigravity.workspace_agent.unavailable` | WARNING | Untether couldn't use its no-shell Workspace agent (with a `reason`); see [above](#antigravity-workspace-agent-file-unavailable) |
| `antigravity.unattended_full_downgraded` / `antigravity.unattended_ask_downgraded` | WARNING | A cron or webhook run would have inherited Full access or Ask me from its chat or `untether.toml`, so it ran as Workspace |
| `config.file_permissions` | WARNING | `untether.toml`, its folder, a backup or a state file (`*.json`, [#1595](https://github.com/littlebearapps/untether/issues/1595)) is readable by other users; `found` says which, `fixes` lists the `chmod` commands ([#1219](https://github.com/littlebearapps/untether/issues/1219), [#1710](https://github.com/littlebearapps/untether/issues/1710)) |
| `config.state_files_tightened` | INFO | Untether made its own older state files owner-only (`0600`) at startup; `files` lists them ([#1710](https://github.com/littlebearapps/untether/issues/1710)) |
| `trigger.webhook.strict_defaults_change` | WARNING | A webhook relies on a default that `webhook_defaults = "strict"` would change (`changes`, `changes_in=0.37.0`) ([#1118](https://github.com/littlebearapps/untether/issues/1118)) |
| `trigger.max_elapsed.reached` / `trigger.quiet_end` | WARNING / INFO | A trigger run hit its `max_elapsed_s` limit, or ended quietly on its sentinel ([#1125](https://github.com/littlebearapps/untether/issues/1125), [#1220](https://github.com/littlebearapps/untether/issues/1220)) |
| `triggers.run_skipped` | INFO | A cron or webhook didn't run: `outcome=capped` (its `max_runs_per_day` is used up) or `quiet_hours` (`deferred=True` if it runs when the window ends) ([#1568](https://github.com/littlebearapps/untether/issues/1568)) |
| `triggers.quiet_hours.no_timezone` | WARNING | A trigger has `quiet_hours` but neither `timezone` nor `[triggers] default_timezone`, so the window follows the host's clock ([#1568](https://github.com/littlebearapps/untether/issues/1568)) |
| `codex.permission_mode.needs_app_server` | WARNING | A Codex chat asked for Ask me, Ask before writes, Auto-review or Plan first on the exec transport; the run was refused ([#421](https://github.com/littlebearapps/untether/issues/421)) |
| `env_policy.dropped` | INFO | Names (never values) removed from a Codex or OpenCode environment on its first run; add any it needs to `[security] env_extra_allow` ([#1241](https://github.com/littlebearapps/untether/issues/1241)) |
| `approval.ingress` | — | Not a log line: one JSON line on stdout for each reply an allowed user sends in an allowed chat (update id, sender, chat, replied-to message, text, date). It comes only from Telegram polling, so a tool reading the journal can check that an approval reply really came through Telegram ([#1462](https://github.com/littlebearapps/untether/issues/1462)) |
| `session.auto_clear_skipped` | INFO | A resumed Codex/OpenCode/Pi run failed for a reason other than the resume, so the saved session was kept (`reason=not_resume_failure`, [#952](https://github.com/littlebearapps/untether/issues/952)) |
| `final.early_delivery_timeout` | WARNING | A live session's first answer took over 60 s to hand to Telegram ([#928](https://github.com/littlebearapps/untether/issues/928)) |
| `final.post_delivery_timeout` | WARNING | The steps after a live session's early answer (outbox files, background status message, closing notices, Stop at limit) ran past their own 60 s limit ([#991](https://github.com/littlebearapps/untether/issues/991)) |

All logs include `session_id` once a session starts, enabling per-session filtering with `grep` or `jq`.

Telegram failures (`telegram.http_error`, `telegram.api_error`, `telegram.network_error`, `telegram.benign_rejection`, `outbox.op.failed`, `transport.send.failed` / `edit.failed` / `delete.failed`) carry a `kind` field naming the message they were for — `progress`, `final`, `bg_status`, `approval_surface`, `approval_notify`, `approval_reminder`, `outline`, `ephemeral` or `followup_notice` (`null` when untagged) ([#823](https://github.com/littlebearapps/untether/issues/823)).

Telegram bot tokens, OpenAI API keys (`sk-...`), GitHub tokens (`ghp_`, `ghs_`, `github_pat_`), `Authorization:`/`Bearer` credentials, JWTs, and `api_key=`/`token=`/`secret=`/`password=` values are automatically redacted in all log output. Token *counts* such as `total_tokens=52000` are left alone.

## Error hints

When an engine fails, Untether scans the error message and shows an actionable recovery hint above the raw error. The raw error is wrapped in a code block for visual separation. Hints are case-insensitive and pattern-matched — the first match wins. Your session is automatically saved in most cases, so you can resume after resolving the issue.

Untether recognises **86 error patterns**, grouped like this:

| Category | Examples | Engines |
|----------|----------|---------|
| Unsupported client | Engine refuses this client version, Gemini individual-tier end-of-life | AMP, Gemini |
| CLI flag and config drift | A flag the installed CLI rejects, a retired Codex config value | Codex, Antigravity |
| Authentication | API key missing/invalid, token refresh, login required | All |
| Subscription & billing | Usage limits, quota exceeded, billing hard limit, AI credits | Claude, Codex, OpenCode, Antigravity, Gemini |
| API overload & server | 500/502/503/504, overloaded | All |
| Rate limits | Rate limited, too many requests | All |
| Model errors | Model not found, invalid model | All |
| Context length | Context too long, max tokens exceeded | Claude, Codex, OpenCode |
| Content safety | Content filter, safety block, prompt blocked | Claude, Gemini |
| Reasoning level | `reasoning.effort` not supported by the model or with web search | Codex |
| Invalid request | Malformed API request | Claude, Codex |
| Network & SSL | DNS, timeout, connection refused, certificate errors | All |
| CLI & filesystem | Command not found, disk full, permission denied | All |
| Signals | SIGTERM, SIGKILL, SIGABRT | All |
| Process & session | No result event, no session ID, execution errors | All |
| Engine-specific | Antigravity upstream cancel, AMP credits/login, Gemini result status | Antigravity, AMP, Gemini |
| Account & proxy | Account suspended, proxy auth, request timeout | All |

For the full list of patterns and hints, see the [Error Reference](../reference/errors.md).

## Loop didn't fire / loop fired too many times

Loop mode (`/config → 🔁 Loop mode`) decides whether Claude can schedule repeated runs. With it on, Untether runs Claude Code's `/loop` schedules itself, with the `[loop]` caps; with it off, Claude can't schedule recurring or timed tasks. ([#289](https://github.com/littlebearapps/untether/issues/289), [#925](https://github.com/littlebearapps/untether/issues/925))

| Symptom | Likely cause | Fix |
|---|---|---|
| Claude says scheduling is off, or points you to Loop mode or `/at` | Loop mode is off (the default), so Untether declined Claude's `CronCreate` | `/config → 🔁 Loop mode → 🔁 On`, then ask again; for a one-off delay use `/at <delay> <prompt>` |
| `⏰ Loop finished — it reached its limit of 20 runs`, or the loop stopped after 20 iterations | Hit the iteration cap (`[loop] max_iterations`, 20 by default). The notice is new in v0.36.1; earlier versions stopped silently ([#1004](https://github.com/littlebearapps/untether/issues/1004)) | Restart the loop with a fresh `/loop`, or raise `max_iterations` in `untether.toml` |
| `⏰ Self-paced wake-up limit reached` and the session closed | A chain of self-paced wake-ups (`ScheduleWakeup`, a dynamic `/loop`) hit `[loop] max_iterations` in a row, in either Loop mode | Send a message to carry on (it resets the count), or raise `max_iterations` |
| A loop fired inside an open session, ignored the caps, or came back after a resume | Untether older than v0.36.0, or `[loop] own_schedule = false`: Claude Code's own scheduler ran the task | Upgrade and leave `own_schedule` at its default (`true`); `/new` starts a session that can't bring the old task back |
| Each loop run comes twice, once as `⏰ /loop · iter` and once as `⏰ Scheduled wake-up` | `[loop] own_schedule = false`, and the session had closed: Untether and Claude Code both run the job (a known limit, [#1773](https://github.com/littlebearapps/untether/issues/1773)) | Set `own_schedule = true`, then `/new` |
| `⏰ Loop finished — it reached its time limit of 4 hours` or `… it expired 7 days after it was created` | Hit the wall-clock cap (`max_total_duration_hours`, 4 h) or the expiry (`expiry_days`, 7) | Restart the loop with a fresh `/loop` |
| `⏰ Scheduled run cancelled — …` | A one-off run Claude scheduled was dropped at a `[loop]` cap before it ran | Ask Claude to schedule it again, or use `/at <delay> <prompt>` |
| Loop fire refused with `🛑 Daily budget reached` | **Stop at limit** is on and the daily budget is spent | Raise `[cost_budget] max_cost_per_day` in `untether.toml`, or wait for the daily reset |
| Loop fires happened but each was a "fresh user turn" rather than autonomous | This is by design — Untether re-issues the original prompt at each fire (see [Schedule tasks → Loop mode](schedule-tasks.md#loop-mode)) | N/A — expected behaviour |
| Loop kept firing after `/cancel` | Before v0.36.0 a Claude session idling after its answer, or a pending `/at` run, could stop `/cancel` from reaching the loops ([#902](https://github.com/littlebearapps/untether/issues/902)), and before v0.36.0 a cancelled loop could come back with your next message ([#926](https://github.com/littlebearapps/untether/issues/926)). A `/cancel` sent while a run is in progress only cancels that run | Upgrade, then send `/cancel` again once nothing is running: it drops `/at` runs and loops together |
| Loop didn't survive a restart | `active_loops.json` is missing or corrupt | Check `journalctl --user -u untether -f` for `loop.restore.read_failed` warnings; the file lives next to your `untether.toml` |

## Related

- [Operations and monitoring](operations.md) — `/ping`, `/restart`, hot-reload
- [Configuration reference](../reference/config.md) — all config options
- [Commands & directives](../reference/commands-and-directives.md) — full command reference
