# Antigravity CLI runner

The `antigravity` engine runs Google's Antigravity CLI (`agy`) for one message at a time and streams its progress to
Telegram. It is a separate engine from the deprecated `gemini` engine, with its own id, sign-in, flags and session
format. Built on [#766](https://github.com/littlebearapps/untether/pull/766) by
[@manuelnaranjo](https://github.com/manuelnaranjo); tracked in
[#558](https://github.com/littlebearapps/untether/issues/558).

!!! note "Google's terms for running agy from another tool"
    Google revised §6 of the [Antigravity Additional Terms](https://antigravity.google/terms) around 1 December 2026.
    It now says that "running the unmodified Antigravity harness through its supported interfaces—such as wrapping it
    with a third-party user interface (e.g., via agent client protocol), calling it as a tool or subagent from another
    harness, using the Antigravity CLI in headless mode, or configuring it through supported customization and
    extension mechanisms (such as custom agents, MCP servers, skills, rules, hooks, plugins, or supported prompt
    extensions)—is permitted."

    §6 still forbids three things: (a) using Antigravity entitlements or credentials (such as OAuth tokens) directly
    in third-party software outside the official Antigravity runtime; (b) modifying or bypassing the runtime, or
    repurposing the harness as a raw model proxy for an external agent loop or inference backend; and (c) "sharing,
    pooling, or reselling individual entitlements across multiple users". Violations "may result in suspension of
    your Antigravity access with an appeal path for re-enablement", with "no impact on your broader Google account".
    Google's FAQ answer
    [Can I use Antigravity CLI headless mode from another harness or share accounts?](https://antigravity.google/docs/faq/#can-i-use-antigravity-cli-headless-mode-from-another-harness-or-share-accounts)
    says the same about `agy -p` ([headless docs](https://antigravity.google/docs/cli/headless)).

    Untether runs Google's own, unmodified `agy` binary headless on your machine, through its documented flags,
    hooks and plugins, and never reads or reuses your Google credentials. On that reading a Google account sign-in is
    within the revised terms. What still matters is (c): **one person's agy sign-in shouldn't be driven by several
    people**, for example a group chat where several members send Antigravity prompts. Keep a personal sign-in to
    chats only you use, or pick a route that isn't one person's entitlement (a Gemini API key or an Enterprise
    sign-in, see [Sign-in routes](#sign-in-routes)).
    The proposal to drop the engine over the old terms ([#1454](https://github.com/littlebearapps/untether/issues/1454))
    was answered on this basis: Untether keeps it. This isn't legal advice.

## Versions and platforms

| | |
|---|---|
| Tested against | agy **1.6.4** (fixtures captured on 1.3.1 to 1.3.5; the drift probes, gated tier included, pass on 1.6.4 (2026-12-24, [#1769](https://github.com/littlebearapps/untether/issues/1769)); file-tool names since 1.5, [#1272](https://github.com/littlebearapps/untether/issues/1272)) |
| Minimum | agy **1.3.1**. An older agy is refused before anything starts: `🛑 Antigravity CLI <version> is older than 1.3.1, which this Untether version needs. Run agy update on the host, then retry.` |
| Tested platform | Linux x86_64 with a file-stored sign-in token. macOS, Linux hosts with a desktop keyring, and ARM64 are untested |

- The version check runs `agy --version` once per agy binary (cached until the file changes). If the version can't
  be read, the run goes ahead: a slow or odd `--version` never blocks a run.
- agy updates itself in place, roughly every 15 minutes. To pin a version, install it into a directory the service
  user can't write. The version in use is logged as `agy_version` on every `antigravity.session.started` line (if
  agy updated itself after the run's version check, the checked version, #1212), and a version newer than the tested one logs `antigravity.version.newer_than_probed`.
- agy doesn't need to be installed on every host. Where it's missing, the startup message lists `antigravity`
  under "not installed".

## Install and select

```sh
curl -fsSL https://antigravity.google/cli/install.sh | bash
```

Untether looks for `agy` on `PATH`, then at `~/.local/bin/agy`. Set `cmd` under `[antigravity]` to use another path.
Select the engine with `/agent set antigravity`, or for one message with the `/antigravity` directive.

## Sign-in routes

Untether never signs agy in. Pick a route on the host. All three are within Google's revised terms (see the note above);
the first two suit a bot that several people use.

1. **Gemini API key.** Set `"modelProvider": "gemini"` in agy's settings file
   (`~/.gemini/antigravity-cli/settings.json`) **and** put `GEMINI_API_KEY` in Untether's environment. The
   environment variable alone does nothing, and agy ignores `GOOGLE_API_KEY` and `.env` files. `GOOGLE_GEMINI_BASE_URL`
   is optional. Google bills this route per token.
2. **Gemini Enterprise / Google Cloud.** Set `AGY_ADC_AUTH=true` with `GOOGLE_CLOUD_QUOTA_PROJECT` and
   `GOOGLE_CLOUD_LOCATION`, using Application Default Credentials. `agy --project` names an Antigravity project (a
   workspace grouping), not a Google Cloud project, and isn't a sign-in setting.
3. **Google account.** Run `agy` once in a terminal on the host and finish the sign-in (over SSH, paste the code).
   agy stores the token in the OS keyring, or in a file under `~/.gemini/antigravity-cli/` when no keyring is
   reachable. On a Linux desktop with a keyring, Untether must be able to see `DBUS_SESSION_BUS_ADDRESS`. It is one
   person's entitlement, so don't let several people drive it (see the note at the top of this page).

Untether passes agy a filtered environment: the standard [engine allowlist](../../../how-to/security.md#engine-subprocess-env-allowlist)
plus four agy-only names (`DBUS_SESSION_BUS_ADDRESS`, `AGY_ADC_AUTH`, `GOOGLE_CLOUD_QUOTA_PROJECT`,
`GOOGLE_GEMINI_BASE_URL`) and anything you add with `[security] env_extra_allow`. `GEMINI_API_KEY`,
`GOOGLE_CLOUD_LOCATION` and `XDG_RUNTIME_DIR` are already on the standard list. Proxy variables such as
`HTTPS_PROXY` and `NO_PROXY` are not: add them with `env_extra_allow` if agy needs them. `NO_COLOR=1` is set unless
you set it yourself.

### One-time notice in chat

On a host where agy uses a Google account sign-in, the first successful Antigravity answer in each chat ends with:

> ℹ️ This host signs Antigravity in with a Google account. Google's Antigravity terms allow Untether to run agy with
> your own sign-in, but not one person's sign-in shared by several people (for example everyone in a group chat);
> Google may suspend Antigravity access for that. More: https://littlebearapps.com/help/untether/switch-engines/#antigravity-cli
> (Shown once in this chat.)

Untether decides this from agy's own `-p /config` report (`modelProvider: "gemini"` means the API-key route) and
from `AGY_ADC_AUTH=true`. If that check fails, the host is treated as a Google sign-in host, so an API-key host can
see the notice once. Shown chats are remembered in `antigravity_notices.json` beside `untether.toml`. The notice was
reworded for Google's December 2026 terms revision ([#1499](https://github.com/littlebearapps/untether/issues/1499)).

## How a run is started

One `agy` process per message, unless `[antigravity] live_sessions` is on (then a Workspace or Full access chat
keeps one warm process between messages, see [Live sessions](#live-sessions)):

```text
agy --input-format stream-json --output-format stream-json --print-timeout 0 [--disable-slash-commands]
    [--conversation=<id>] [--model=<model>] [--effort=<level>]
    (--mode=accept-edits --agent=untether-workspace | --mode=plan --agent=untether-workspace
     | --dangerously-skip-permissions)
```

- **The prompt goes on stdin**, as one line `{"event":"user","message":{"content":"…"}}`, and stdin is then closed
  (a warm process keeps it open and gets each follow-up as another such line).
  It is never on the command line, so it can't be read from the process list or mistaken for a flag.
- `--disable-slash-commands` makes a prompt that starts with `/` an ordinary message. Untether adds no prefix.
  Two runs go without the flag: Plan first, which escapes a `/`-leading prompt itself (see
  [Permission modes](#permission-modes)), and agy's own `/compact`
  ([#1114](https://github.com/littlebearapps/untether/issues/1114), see [`/compact`](#compact)).
- `--print-timeout 0` is agy's default (no limit) made explicit. If agy ever hits a print timeout it reports
  success with a partial answer, so Untether logs `antigravity.print_timeout` when it sees that line. A cron or
  webhook with `max_elapsed_s` passes `--print-timeout=<n>s` instead
  ([#1125](https://github.com/littlebearapps/untether/issues/1125)). Before accepting success, Untether waits up to
  half a second for stderr to finish, so a timeout line just after the result also counts
  ([#1927](https://github.com/littlebearapps/untether/issues/1927)). Untether reports the timeout as an error
  ("Stopped at this trigger's time limit …", with the next step and no "send again" fallback, partial answer kept, journal
  `max_elapsed`) rather than as an answer.
- The last arguments are the permission mode: `--mode=accept-edits --agent=untether-workspace` for Workspace,
  `--mode=plan --agent=untether-workspace` for Plan first, and `--dangerously-skip-permissions` only in Full access
  or in Ask me once the gate is ready (see [Permission modes](#permission-modes)). The `--mode` and `--agent`
  values are fixed; nothing a user types reaches them.
- **Values are always joined to their flag** (`--model=<model>`, `--conversation=<id>`, `--effort=<level>`), and
  each is checked first. agy reads a separate value that starts with a dash as another flag, so Untether never
  passes one as its own argument. A model id may use ASCII letters, digits and `. _ - : / @ +`, must start with a
  letter or digit and be at most 128 characters; a conversation id may use letters, digits, `_` and `-`; effort is
  one of agy's level names. A model or conversation id that fails the check is refused before agy starts
  (`antigravity.argv.invalid_value` in the logs, without the raw value):

    > 🛑 That model id isn't valid for Antigravity, so nothing was started. A model id uses letters, digits and
    > . _ - : / @ + only, with no spaces and no leading dash (for example gemini-4-hydrogen). Set one with /model set,
    > or go back to the default with /model clear.

    > 🛑 That Antigravity conversation id isn't valid, so nothing was started. Send /new to start a fresh
    > conversation.

### Resume

Final messages end with the resume line:

```text
`agy --conversation <conversation_id>`
```

That line is what you copy into a terminal. Replying to it (or chat mode) resumes the conversation; Untether
itself passes the id to agy in the joined form `--conversation=<id>`.

### One conversation per project

agy keeps working in the folder a conversation started in. Resumed from another folder, its shell and "here" still mean
the old one, while `init` names the new one and Workspace's file check allows only the new one ([#1864](https://github.com/littlebearapps/untether/issues/1864),
agy 1.6.4). So a chat or topic saves one conversation per project and branch, as OpenCode and Pi do: after `/ctx set` a
plain message starts a new one (`🆕 Started a new session here. …`, `session.kept_elsewhere`), and switching back resumes
the old one.

Untether also records where each conversation it starts begins: folder, project and branch, in `antigravity_folders.json`
beside `untether.toml` (the newest 2,000; a file that can't be read is left alone, a broken one is moved to `.corrupt`). While it can't be read,
a run that resumes a conversation starts nothing and asks you to send the message again. A run that would resume one in another folder starts nothing
(`antigravity.conversation.other_folder`, INFO, `prespawn_blocked=session_other_project`) and gets a plain reply:

- **A resume line from another project or branch:** `That conversation belongs to /<project>, and Antigravity can't move it
  to another folder. …`, with how to carry it on.
- **The same project, whose `path` or branch folder has changed:** `This project's folder has changed since the conversation
  started …`, which asks for `/new`.
- **`/continue`:** the shared-conversation reply below.

A saved entry without a project (0.36.3rc10 or earlier) isn't used: nothing says where it was started. The first message
after the update starts a new conversation and says so once (`🆕 Antigravity started a new conversation because of the
Untether update. …`, `session.kept_elsewhere` with `before_update=true`), and the entry goes when the new one is saved. The
same happens after going back to an old version and forward again, unless the chat has a conversation saved for its project:
that one is resumed, without a word about the entry. OpenCode and Pi still use such an entry.

A resume line or `/continue` for a conversation Untether has no record of works: one from before 0.36.3rc11, one started in
a terminal, or one whose record was lost. Refusing those would block every conversation started outside Untether. agy goes on
in the folder it was started in, whatever project the chat is on, and later messages in that project follow it until `/new`.
In Ask me the cards say so (`agy's workspace isn't this
chat's project`), on shell commands too, and "Always allow" neither covers a command there nor is offered.

One more limit: with a project `path` that is a symlink, pointing it at another folder while a live session is open isn't
noticed until that session closes (about a minute after its last answer). After that the conversation is refused as above.

### `/continue`

`/continue` resumes the conversation agy last ran from **this project's own directory**, including one you started
in a terminal there. Untether doesn't pass agy's `--continue`: on agy 1.3.3 that flag also resumes a conversation
from a parent or a child directory, and Untether's projects are often nested
([#1039](https://github.com/littlebearapps/untether/issues/1039)). It reads the one file where agy records the last
conversation per directory, `~/.gemini/antigravity-cli/cache/last_conversations.json`, takes the entry for the run
directory and passes `--conversation=<id>`.

- **The path must match exactly.** The run directory is resolved to its real path (absolute, symlinks resolved, no
  trailing slash) and compared with agy's entries as written. A parent, child or sibling directory never matches,
  and letter case is never folded. An entry agy recorded under a symlinked spelling of the directory doesn't match
  either; start the conversation from the real path.
- **A start or an exit isn't a turn** ([#1936](https://github.com/littlebearapps/untether/issues/1936)). agy 1.6.5 writes the entry when a process starts and again as it
  exits, in a terminal too, but not when a turn ends (1.6.4 did that as well). So of two live sessions in one directory
  the one opened or closed last would win, not the one used last. Untether closes only the session that holds the
  conversation it resumes, and corrects the entry from its own turns: when an idle session of its own exits after a
  later turn elsewhere, and when an open session gave a later answer or got a later message. The second correction
  applies only while nothing has written the file since one of Untether's own processes did, because a turn in an open
  terminal session leaves no trace. So after a terminal run, a restart of Untether, or an agy start or exit in any other
  directory, `/continue` can still pick (and close, or be refused for) the session opened last. The first one doesn't
  notice when the conversation that was closed is run again in a terminal. A terminal run is also lost when an idle
  session of Untether's in the same directory closes after it (by itself about a minute after its last answer, or for
  the next `/continue` if a `/continue` started it): agy then writes that session's conversation once more. Its file
  can't show whether the terminal was used after the session's last answer or only exited after it, so Untether goes by
  its own last turn.
- **One process per conversation** ([#1931](https://github.com/littlebearapps/untether/issues/1931)). `/continue` takes the session lock of the
  conversation it looked up before the checks and the spawn (`claim_session`), as a resume by id does, so a message or a
  second `/continue` can't start another `agy` on it. While a run has it, `/continue` is refused.
  Prepared again in a stricter mode ([#1915](https://github.com/littlebearapps/untether/issues/1915)), it stays with the conversation it took.
- **No entry, no run.** Untether replies `No Antigravity conversation for this project yet — send a normal message
  to start one.` and agy isn't started.
- **A conversation listed under two directories isn't resumed.** After a cross-directory resume agy writes the
  other directory into that file too, so an entry means "last run from here", not "started here". When this
  directory's conversation id also appears under any other path, Untether can't tell which project it belongs to
  and replies `Antigravity's most recent conversation in this folder has also been run from another folder …`.
  This is what an earlier 0.36.1 pre-release `/continue`, or `agy --continue` in a terminal, can leave behind. It
  clears once either directory has a newer conversation of its own. If the other directory's entry is replaced
  first, the leftover entry is no longer detectable and is resumed as this directory's last conversation.
- **The file is treated as untrusted.** If it is unreadable, not a regular file, over 1 MiB, not JSON, not an
  object of strings, or the entry isn't a conversation id, Untether replies `Untether couldn't read Antigravity's
  record of recent conversations …` and agy isn't started. It never falls back to `--continue`.

A refusal is logged as `antigravity.continue.refused` with a `reason`; none of them changes the chat's saved
session. It arrives as a plain reply in place of the progress message, with no `error · antigravity` header and no
quota line, and the run's `session.summary.no_events` is logged at INFO with `prespawn_blocked=continue_unresolved`
rather than as a WARNING ([#1047](https://github.com/littlebearapps/untether/issues/1047)). To resume a particular
conversation instead, reply to its resume line.

agy's file can still list a conversation that has since been deleted. Untether then stops agy as it does for any
unknown id (below) and replies `The conversation Antigravity had recorded for this project no longer exists, so
nothing was resumed. …`. The id came from agy's record, not from the chat, so the chat's saved session is kept and
the reply carries no resume line. The same holds for every engine: a failed `/continue` never clears the chat's
saved session.

If the conversation id is unknown, agy before 1.5.20 prints a warning and silently starts a new conversation;
Untether stops agy before your message runs somewhere you didn't pick. agy 1.5.20 and later refuse instead, with an
error result that names the unknown id; Untether never saves that id as the chat's session
([#1471](https://github.com/littlebearapps/untether/issues/1471)). Either way it replies: `That Antigravity
conversation no longer exists … send your message again to start a new one.` If the dead id was the chat's saved
session, it is cleared, unless the id came from `/continue` (above); a stale resume line for another id leaves the
saved session alone.

### A project is required

agy edits files in its working directory, so Untether refuses to run it without a project, and never in the home
directory, `/` or the bot's own directory:

> Antigravity needs a project — bind this chat with /ctx set … or a [projects.*] entry. It won't run in the bot's
> own directory, because it can edit files there.

A cron or webhook uses only its own `project`, never the chat's, so its refusal says to add `project = "…"` to it
([#1786](https://github.com/littlebearapps/untether/issues/1786)).

## Permission modes

Headless agy can't stop mid-run to ask by itself (Ask me does it through [Untether's agy gate](#untethers-agy-gate)),
so the mode is chosen before the run: `/config` → **Permission mode**, or
`permission_mode` under `[antigravity]`. See
[Antigravity CLI — Permission mode](../../../how-to/interactive-approval.md#antigravity-cli-permission-mode) for the
user guide.

| Mode | Value | Flag | What happens |
|---|---|---|---|
| **Workspace** (default) | `workspace` | `--mode=accept-edits` `--agent=untether-workspace` | agy's own accept-edits mode under its `request-review` policy, run as Untether's [no-shell agent](#the-workspace-agent): file edits in the project and temp folders go ahead; the model has no shell, web, MCP or subagent tool; files outside the project are blocked by agy. Not a sandbox. Without `--mode`, headless agy refuses every write outside a temp folder (agy 1.3.3) |
| **Full access** | `full` | `--dangerously-skip-permissions` | Every tool is approved, including shell, network and files outside the project |
| **Ask me** | `ask` | `--dangerously-skip-permissions`, agy's default agent, no `--mode` — **only** once [Untether's agy gate](#untethers-agy-gate) is ready for the project | Untether's gate is the only check: reads and edits inside the project run on their own; shell, web, MCP, browser, subagents, timers, files outside the project and protected files get an approval card in Telegram. Refused before agy starts when the gate isn't ready. See [Ask me](#ask-me) |
| **Plan first** | `plan` | `--mode=plan` `--agent=untether-workspace`, no `--disable-slash-commands` | agy's own plan mode under the [no-shell agent](#the-workspace-agent): it reads the project, writes a plan and stops; nothing in the project changes. The plan is posted with **Approve Plan / Deny / Let's discuss**; Approve resumes the conversation in Workspace. See [Plan first](#plan-first) |

Rules the runner enforces:

- **Order of precedence:** the chat or topic setting (or a cron's own `permission_mode`), then
  `[antigravity] permission_mode`, then Workspace.
- **Fails closed.** An unknown stored value runs as Workspace and logs `antigravity.permission_mode.unknown` once.
  An unknown value in `untether.toml` is a config error. `permission_mode = "full"` in `untether.toml` logs
  `antigravity.full_access_from_toml` once.
- **Scheduled runs never inherit Full access or Ask me.** A cron gets either only from its own `permission_mode`
  (`"full"` / `"ask"`); a chat's or `untether.toml`'s choice never reaches it. Otherwise the run is Workspace
  (`antigravity.unattended_full_downgraded` / `antigravity.unattended_ask_downgraded`).
- **The bypass flag has one source.** `decide_antigravity_mode` (in `runners/antigravity.py`) is the only place that
  grants `--dangerously-skip-permissions`; `build_args` only reads its decision. Without a ready gate, Ask me never
  gets the flag, even when `build_args` is called directly.
- **agy's own settings are checked.** Before a Workspace run Untether asks agy for its settings with a zero-token
  `agy -p /config` (cached for an hour per agy version and settings file). If `toolPermission` is anything other
  than `request-review` or `strict`, the run is refused: `agy's own settings change its permission checks
  (toolPermission: always-proceed), so Untether won't run Workspace mode — set it back to request-review or pick
  Full access in /config.` The same check runs on the `permission_mode` agy reports in its first event, and stops
  agy before any tool.
- **One check may be missing, never both** ([#1044](https://github.com/littlebearapps/untether/issues/1044)). Either check can come back empty: `agy -p /config` can fail
  or time out (a failure is cached for five minutes) or return no `toolPermission`, and agy's first event can lack
  `permission_mode` or be missing altogether.
    - *One missing, someone in the chat:* the run goes ahead on the other check and shows a ⚠️ row saying which one
      was missing (`antigravity.permission_mode.unconfirmed`).
    - *Both missing:* nothing has confirmed the setting, so agy is stopped at its first event (or at its first step
      when there is no first event): `Untether couldn't confirm agy's tool-permission setting: …`
      (`antigravity.permission_mode.unverified`).
    - *Cron or webhook run:* held before agy starts when the `agy -p /config` check alone gave no value
      (`Untether couldn't read agy's tool-permission setting before this run (…), so this scheduled run is held.`),
      because nobody is there to read a ⚠️ row. The next fire checks again. `/at` and `/loop` runs follow the
      attended rule.
    - Full access is unaffected: it doesn't depend on the setting.
- **Widened settings are shown.** `permissions.allow` rules or `allowNonWorkspaceAccess` in agy's settings add a
  ⚠️ row (once per project and settings change), and the footer label becomes
  `workspace (agy allows files outside the project)`. With the 🏷 line hidden (#243) that
  label shows as a ⚠️ footer line instead.

### Ask me

Ask me ([#980](https://github.com/littlebearapps/untether/issues/980), phase 14) needs
[Untether's agy gate](#untethers-agy-gate) on the host. The run starts only when all of these hold, checked before
agy starts (otherwise it is refused with a plain reply and nothing runs; `antigravity.permission_mode.gate_refused
reason=…`):

| Check | Refusal (`prespawn_blocked`) |
|---|---|
| The plugin is installed | `gate_missing`: run `untether agy-gate install` on the host |
| The plugin is unedited and current, agy hasn't disabled it, and `agy -p /hooks` lists it for the project; the planted-config scan finished | `gate_not_ready`, with the reason (e.g. `agy plugin enable untether-gate`) |
| The project doesn't contain Untether's own package, its venv or the plugin folder (REVIEW-2 B3) | `gate_self_protect` |
| No hook group of another source (`-p /hooks`, any event) and nothing in the planted-config scan: the project's `.agents/` hooks, plugins, MCP servers and agents, agy's user-level plugins and agents. User-level `hooks.json` is judged by `-p /hooks`; user-level `mcp_config.json` by `agy mcp list` (an existing file with no servers, as on lba-1, is fine; a failed listing counts as "has servers"). Exception: this chat's trust record for exactly that set, on an attended run ([Trusted agy config](#trusted-agy-config), [#1032](https://github.com/littlebearapps/untether/issues/1032)) | `gate_foreign_config`, naming the paths, with **🔓 Trust current config…** when the set can be trusted |
| The run's socket is listening | `gate_not_ready` |

Then agy runs with `--dangerously-skip-permissions` on its default agent and no `--mode` (the no-shell Workspace agent
would leave nothing to ask about, and `--mode` takes one value). The gate is **required** for the run: every tool
call gets an explicit `allow` or `deny` (never "no decision", which would let agy run it), and the liveness check and
the stepIdx tripwire stop the run (see [Liveness, tripwire](#liveness-tripwire-stop)). Ask me runs are always one
agy process per message (no warm session).

**Reading a call the way agy does.** agy is a Go program, and Go's JSON decoder matches field names
case-insensitively, so the gate maps every argument onto agy's own spelling first (`commandline` is `CommandLine`) and
**denies** a call outright when two keys fold to the same name, a key isn't plain printable ASCII, or the arguments
aren't an object (`antigravity.gate.ambiguous_args`; agy is told to call again with each argument once). The hook
denies a payload with duplicate JSON keys, or keys that differ only in case, before it reaches Untether. Only **plain absolute paths** (no `~`, `.` /
`..` parts, doubled or trailing slashes, control characters) can be on the safe list, so Untether and agy can't
resolve a path differently, and a safe-listed tool may carry only the argument names agy uses for it (from live
hook payloads, agy 1.3.3 / 1.3.4); anything else asks.

**What runs without asking** (`antigravity/gate_policy.py`, the safe list; exact tool names): `command_status`,
`list_permissions`, `wait`, `wait_5_seconds`, `finish` (when they name no path); `view_file` / `read_file`, `list_dir`,
`find_by_name`, `grep_search` when every path they name is inside the project or the conversation's own artifact
folder (none: agy searches its workspace) and, for the two searches, no value starts with `-` (security review 3 M4:
it could reach a search program as a flag); and `write_to_file`, `replace_file_content`, `multi_replace_file_content`
(agy 1.5.x: `write_file`, `edit_file`; path `Path`, [#1272](https://github.com/littlebearapps/untether/issues/1272))
when every path argument (`TargetFile` / `Path` and any other `…Path` / `…File` / `…Dir` key, realpath'd — the nearest
existing parent for a new file, so a symlink out of the project resolves outside it) is inside the project or the
artifact folder (`~/.gemini/antigravity-cli/brain/<conversation id>/`, a UUID-shaped id, the folder itself under
agy's `brain/`, equal to the payload's `artifactDirectoryPath` when it names one; edits only to top-level `*.md` /
`*.md.metadata.json` and `scratch/`, never `.system_generated/`), the payload's `workspacePaths[0]` is the project,
the file isn't protected, and no part of the path below the project folder is a symlink (it could be repointed
before agy acts). A folder below the project holding its own `.git` (submodule, nested repo, git worktree) and every
configured project's `@branch` worktree root (`worktrees_dir`, from the live config) count as **outside** the project
(security review 3 H1). Reads follow the same link rule. An existing target must be a regular file with a single name
(no hard link) — or, for a read, a folder. Plain absolute paths exclude lone surrogates and U+FFFD (Go reads an
unpaired surrogate as U+FFFD).
Shell commands are never parsed: every `run_command` asks. **The safe list is best effort** against a model that
can make links: the check runs when the hook fires and agy acts a moment later, so a shell command you approve (or a
daemon it started) can change what a later "in-project" path means. Approving a shell command is approving that. A
non-string path, a NUL byte, arguments that aren't an object, or any error while checking asks. A subagent reporting back to its parent
(`send_message` to a conversation of this run, with only agy's `Recipient` and `Message` fields) is internal and runs
too.

**What asks:** everything else — `run_command`, `send_command_input`, `manage_task`, `schedule`, `run_workflow`,
`notebook_execution`, `read_url_content`, `search_web`, `call_mcp_tool`, MCP resources, every browser tool,
`invoke_subagent` and the other agent tools, `generate_image`, `sed_file` and `notebook_edit` (path argument not yet
probed), any tool this version doesn't know, any call from a conversation that isn't this run's or a known
subagent's, and edits that are outside the project, protected or in Untether's own files. **Protected**, matched
case-folded at any depth (`_PROTECTED_DIR_NAMES` / `_PROTECTED_DIR_PAIRS` / `_PROTECTED_FILE_NAMES`): folders
`.agents/`, `.gemini/`, `.claude/`, `.codex/`, `.opencode/`, `.pi/`, `.cursor/`, `.git/`, `.husky/`, `.lefthook/`,
`.vscode/`, `.devcontainer/`, `.github/workflows/`, `.github/actions/`; files `.mcp.json`, `opencode.json`,
`opencode.jsonc`, `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `AGENTS.override.md`, `GEMINI.md`,
`.pre-commit-config.yaml`, `lefthook.yml` / `.yaml` (and `.lefthook.*`, `lefthook-local.*`), `.envrc`, `mise.toml`,
`.mise.toml`, `mise.local.toml`; the configured `files.outbox_dir` (from the project root); and Untether's default
file deny globs, derived from `settings.DEFAULT_DENY_GLOBS` so the two never drift ([#1663](https://github.com/littlebearapps/untether/issues/1663)): `.env*`, `.envrc`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, SSH keys (`id_rsa`, `id_ed25519`, `id_ecdsa`, `id_dsa`, `.ssh/`), `.netrc`, `.npmrc`, `.pypirc`, `.dev.vars`, `.aws/credentials`, `credentials.json`, `.git-credentials`, `.pgpass`. Your own `deny_globs` setting does not change this list. Known limits ([#1668](https://github.com/littlebearapps/untether/issues/1668)): the list gates edits only, so an in-project read of a protected or secret file is allowed without a card, and globs an operator adds to `deny_globs` get no card. **Untether's own files**:
its package, venv, `sys.base_prefix`, the plugin folder, and this instance's config file and its folder.

**Diff preview** ([#1090](https://github.com/littlebearapps/untether/issues/1090)): `/config` → **Diff preview** is
offered in an Antigravity chat wherever Ask me can run (`diff_preview_supported()`, the same plugin check as Ask
mode); it changes nothing in the other modes, which have no approval cards. The chat's override reaches the gate as the
run's `diff_preview` option (`GateRun.diff_preview`) with Claude's semantics: **on** makes in-project edits ask too
(verdict `preview`), with the diff; **off** keeps them on the safe list and leaves the diff off every card (an edit
card names the file as `📝 <path>` instead; command, subagent and other previews always show); **not set** keeps
in-project edits on the safe list and shows the diff on the cards that do appear. An unattended run with it on denies
those edits like any other card (#835).

**The card** is registered in the engine-neutral registry (`kind="tool"`, the `ia:` callback prefix) and posted as a
⚠️ row with buttons: `Permission Request [agy] - <what>` (`shell command`, `write a file (outside this project)`,
a read's reason too since [#1083](https://github.com/littlebearapps/untether/issues/1083),
`MCP tool <server>/<tool>`, `start subagents` …), then a preview built from agy's own `toolCall.args`, then a
`Reason:` line when the heading has none ([#1816](https://github.com/littlebearapps/untether/issues/1816)):

- `run_command`: `$ <command>`, first and verbatim (a fenced block when it has several lines or is long; past 1,500
  characters only its first and last 600 with a warning that the middle isn't shown, and no "Always allow"; a call
  with no command line says so), `in <dir>` when `Cwd` isn't the project, `(agy's workspace isn't this chat's project)` in the
  heading when agy says it works in another folder ([#1864](https://github.com/littlebearapps/untether/issues/1864)),
  `moves to the background after N s if still running` (`WaitMsBeforeAsync`), and a ⚠️ line for `IsDaemon` (a daemon
  approved once keeps running after the turn).
- `replace_file_content` / `multi_replace_file_content`: `📝 path` and `-` / `+` lines (the first two chunks, then
  `…N more chunks`, with the number that replace every match; a shown chunk with `AllowMultiple` says so, [#1834](https://github.com/littlebearapps/untether/issues/1834)); `edit_file` (1.5.x) the same from `Target` / `Replacement` and `Edits`, plus *May change every match in this file, not only one.* when `AllowMultiple` is missing: agy 1.6.4's binary holds one `edit_file` text without that argument ("every occurrence is replaced", found in all 25 recent saved conversations checked) and one where it defaults to false and two matches fail the edit, and a call doesn't say which it was; `write_to_file` /
  `write_file`: `+` lines and `(overwrites an existing file)`.
- `invoke_subagent`: each subagent's role and its prompt in full (and any other field of the spec); each one's own
  tool calls come back as their own cards (P-H8), labelled `from subagent: <role>`.
- anything else (security review 3 M1): **every** argument but `toolAction` / `toolSummary`, each in full — inline
  code when short and single-line, otherwise a fenced block (past 1,500 characters its start and end with
  `⚠️ long value (N characters): … aren't shown`), within a 3,000-character card budget after which a ⚠️ line names
  every argument left out. The tool's own arguments come first (`_TOOL_KEYS`, agy 1.3.4's schemas from hook payloads:
  `read_url_content` `Url`; `schedule` `Prompt`, `CronExpression`, `DurationSeconds` …; `define_subagent`
  `system_prompt`, the `enable_*` switches …; `_PRIMARY_KEYS` where the schema is unknown: `open_browser_url` `Url`,
  `send_command_input` `Input`, `call_mcp_tool` `ServerName` / `ToolName`), then any argument that tool's schema
  doesn't have, each marked `⚠️ •` under a `⚠️ arguments agy's <tool> doesn't have: …` line. A value whose key looks
  like a secret (`token`, `secret`, `password`, `apikey` …) is shown as `•••` with "hidden: its name looks like a
  secret — Deny unless you expected one here". `define_subagent` adds `⚠️ the new subagent gets …` for each
  `enable_*` switch that is on.
- every string from the call is shown with control and invisible format characters (bidi overrides, zero-width
  spaces) as `⟨U+XXXX⟩`, and file paths can't carry a line break into the card.
- every argument that changes what runs and isn't already in the preview is listed in full (`• BypassSandbox =
  \`true\``), one that isn't among that tool's known argument names first and marked ⚠️; an edit whose path resolves
  elsewhere says `→ resolves to …`; a `Cwd` that isn't a plain absolute path is flagged. agy's descriptive fields
  (`Description`, `Instruction`, `toolSummary` …) are never shown as what runs on a command or edit card.
- **Always allow** is offered only when agy works in this run's project ([#1864](https://github.com/littlebearapps/untether/issues/1864)), for a shell command shown in full, with no extra arguments and a plain absolute
  `Cwd` (or none). A field agy decodes to its Go zero value counts as absent ([#1085](https://github.com/littlebearapps/untether/issues/1085):
  `RunPersistent` / `BypassSandbox` / `IsDaemon` exactly `false`, an empty `RequestedTerminalID`, or `null`), for the
  offer and for matching a grant; the card still lists them, and any other value keeps the button off. The command and
  `Cwd` may not hold a control, format, private-use, unassigned or surrogate character or any
  space but the ASCII one (tabs and line feeds are fine). Grants compare the command trimmed of ASCII spaces and line
  feeds only (security review 3 M2: Python's `strip()` also drops U+3000 and U+001C–U+001F).
- agy's own one-line summary last, escaped: `agy says: …` (model text, never in place of the arguments).

Buttons: **✅ Approve**, **❌ Deny** and, for a shell command, **✅ Always allow this command here** (exact
`CommandLine` and `Cwd`, for this chat and agy conversation, in memory only, at most 50; a run of the conversation
in another mode, `/new` or a restart clears it; never used by cron or webhook runs; logged as a hash). Approve →
`allow`; Deny → `deny` with "The user denied this in Telegram (Untether). They can't see your tool calls — explain
in your reply what you were trying to do and ask how to proceed. Don't retry the same call." agy shows it as the
step's error (`tool call denied by pre-tool hook: …`), which Untether's row shows as `blocked: denied in Telegram`.
No answer within the wait (`untether agy-gate install --wait-s`, default 900 s, shortened by `[antigravity]
approval_timeout_s`) → `deny` "No answer in Telegram within 15 min — the tool was blocked. …" and the card reads
`⏱️ Timed out: denied after 15 min`. The hook going away withdraws the card. The usual reminder, push and
"waiting for approval" stall suppression apply (the engine state reports the held request). At most 20 cards a minute
per run. The originator check (`approval_originator_only`, #388) applies to these buttons.

**Unattended runs** (#835): a cron whose own `permission_mode = "ask"` runs gated, and every tool off the safe list
is denied at once with Untether's unattended text, logged `permission.unattended_deny engine=antigravity`, with one
`🔒 Unattended run — denied …` row and the final's `🔒` footer. A chat's Ask me never reaches a cron or webhook (it
runs as Workspace).

**agy's reported mode:** under the bypass flag agy's first event says `permission_mode: always-proceed`. A stricter
value is warned once (`antigravity.permission_mode.bypass_unreported`); any other value stops the run before a tool
(`antigravity.permission_mode.mismatch`).

**Switching modes needs `/new` across agents** (R3-3, D38): Workspace and Plan first start a conversation on the
no-shell agent, Ask me and Full access on agy's default agent, and agy keeps a conversation on the agent it started
with. A chat switched from Workspace to Ask me therefore has no shell to ask about until `/new`; the `/config` toast,
the page and `/planmode` say so. Ask me ↔ Full access and Workspace ↔ Plan first need no `/new`.

### Trusted agy config

**Trust current config** ([#1032](https://github.com/littlebearapps/untether/issues/1032)) lets Ask me run beside agy
config that Untether doesn't manage, once a chat admin has seen exactly what it is. It never changes what agy loads and
never writes under `~/.gemini`.

- **The offer.** An attended Ask me run refused only with `gate_foreign_config` carries **🔓 Trust current config…**
  when Untether could fingerprint the whole set. The tap shows the files and hook groups, a 12-character digest and
  what the gate no longer covers, with **✅ Trust** and **Cancel**. ✅ Trust works only after that disclosure (two taps),
  once, in the chat the refusal was posted in, within an hour; it stores what the disclosure showed, never a
  recomputation. Nothing re-runs: send the message again.
- **The fingerprint** (`antigravity/gate_trust.py`): sha256 over the run folder, the project root, agy's full version,
  the planted-config scan's agy digest (every file in scope, content or stat stamp), the other hook groups exactly as
  `agy -p /hooks` lists them (so a group in agy's `settings.json` counts) and `agy mcp list`'s output. Any change asks
  again, an agy update included.
- **Never trustable** (the refusal says why, no button): another `PreToolUse` hook, enabled or not (agy runs same-event
  hooks in sequence and a PreToolUse answer can approve or rewrite a call after Untether's gate, D1); a custom agent
  with a `hooks` key (even `hooks: []`) or front matter Untether can't read the way agy does, and every user-level
  agent (stat only, D33): agy's `-p /hooks` never lists an agent's hooks (probe 1032-0, agy 1.5.18); an unfinished
  scan, a failed `agy mcp list` or an unknown agy version.
- **Scope and who.** One record per chat and project root (`antigravity_trust.json` beside `untether.toml`, written owner-only, 0600, since it can switch on the bypass; a copy anyone else can write, or owned by another user, trusts nothing). In a
  group only an admin can open the disclosure, trust, cancel or revoke (#1042 admin gate, refused before any toast).
  Crons and webhooks never use a record and never get a button; `/at` and loop fires count as attended.
- **Still guaranteed in a trusted run:** every tool call reaches Untether's `PreToolUse` hook and needs its `allow`
  (safe list) or your tap; the liveness check and tripwire still apply; MCP tool calls still always ask.
- **Every in-project edit asks in a trusted run** (Codex reviews, Nathan's decision 2026-11-26): a trusted hook can
  run any project file (a script behind `npm run check`, an imported module, a test, a `tsconfig.json` plugin),
  so no list of protected files can be complete. In a run that uses a trust record, every write-class tool
  (`write_to_file`, `replace_file_content`, `multi_replace_file_content`, `write_file`, `edit_file`) that the safe
  list would otherwise allow inside the project gets a card instead (`GateRun.trusted_config` → `gate_policy`
  reason `trusted`: "this run uses trusted agy config, so every edit asks"). Reads are unchanged; deletes, moves
  and new symlinks go through the shell, which always asks; outside, protected and Untether's own files keep their
  own reasons. The disclosure says so before the admin trusts. Untrusted Ask me runs are unchanged.
- **Not covered (the risk the admin accepts):** the trusted hooks' own commands run without asking, see each call's
  arguments and the prompt, and can add instructions or keep a turn going; trusted MCP servers start and run
  unprompted; code they reach outside the project can change without the digest changing (`npx`-fetched
  packages, `PATH` lookups, scripts named by user-level hooks); an edit you approve is yours, and a trusted hook
  may run it; and a config swap between Untether's pre-spawn checks and agy loading the config (Codex review
  finding 2, T3: a writer already running in the project can change `.agents/` after the scan; accepted residual,
  the same window an untrusted Ask me run has; the post-run re-scan revokes, but a change reverted before it is
  invisible).
- **Fails closed.** A missing, unreadable, corrupt, wrong-version or symlinked trust file means no records; a record
  with a wrong-typed field is dropped; a failed save reports "Nothing was trusted". A change to the agy set seen by
  the post-run re-scan, or a re-scan that fails or times out, removes the record (`reason=changed_during_run` /
  `recheck_failed`), and a removal is kept in memory even when the file can't be saved.
- **Revoke** in `/config` → 🔐 Telegram approvals: the page shows the record (items, digest, date, and "changed
  since" when the newest fingerprint differs) with **🔒 Revoke trust**.
- **Seen in:** the footer label `ask me · trusted agy config`; logs `antigravity.config_trust_offered`,
  `.config_trusted`, `.config_trust_used`, `.config_trust_stale`, `.config_trust_revoked` (`reason=user` /
  `changed_during_run` / `recheck_failed`), and `trust=<reason>` on `antigravity.gate.precheck_failed
  reason=foreign_config`.

### Plan first

Plan first ([#981](https://github.com/littlebearapps/untether/issues/981)) uses agy's native plan mode and approves
by resuming the conversation; there is no hook gate and nothing is held open.

1. **The plan turn.** `--mode=plan --agent=untether-workspace`, under agy's `request-review` policy (the same
   `toolPermission` checks as Workspace). `--disable-slash-commands` is left off, because it turns `--mode=plan`
   into a no-op; a prompt that starts with `/` is sent as `Task: /…` instead, since agy would otherwise run it as
   one of its own slash commands and end the session. agy writes one plan artifact into the conversation's own
   folder, `~/.gemini/antigravity-cli/brain/<conversation id>/` (with a `<name>.metadata.json` sidecar that says
   `"requestFeedback": true`), and ends the turn by itself. Probed on agy 1.3.3: 5 of 5 plan turns stopped with
   the project untouched (2026-10-12), and again on 2026-10-13.
2. **Finding the plan.** agy's `result` looks like any other turn's, and `init.permission_mode` is
   `request-review` for plan and Workspace runs alike. The only signal is a finished `write_to_file` step (agy 1.5.x:
   `write_file` / `edit_file`, [#1272](https://github.com/littlebearapps/untether/issues/1272)) whose `TargetFile` (1.5.x: `Path`) resolves (after `realpath`) to a `.md` file directly inside that folder. Untether reads that one
   file and its sidecar, nothing else under `~/.gemini`: never a link out of the folder, another conversation's
   folder, `walkthrough.md` or `task.md`, and never a file whose sidecar says `requestFeedback` is not true. The
   plan is capped at 20,000 characters in Telegram; a longer one has no Approve button, because nobody could read it all. The final is split even with
   `message_overflow = "trim"`, and if a part of it can't be sent the card says so and has no Approve button either.
3. **The card.** The final shows `📋 Plan — <file>`, the plan, then agy's own reply. Right after it comes a card
   with **✅ Approve Plan**, **❌ Deny** and **💬 Let's discuss**. The card answers only in the chat it was posted
   in, only once, and only while it is the conversation's newest plan (see step 7);
   cards last 24 hours and don't survive a restart. With `approval_originator_only` on, only the person whose
   message started the plan run can answer it.
4. **Approve** queues a follow-up in the chat, like a reply: agy resumes the same conversation with
   `--mode=accept-edits` (Workspace) and the prompt `The plan is approved. Implement it now.`, in the plan run's
   own project and branch (refused if that directory changed meanwhile). The footer reads
   `workspace · plan approved` and the final starts `📋 Plan (approved) — <file>`. The chat stays in Plan first,
   so the next message plans again.
5. **Deny** runs nothing. The conversation is kept: a message carries on planning, `/new` starts over.
6. **Let's discuss** runs nothing either. Your next message goes to the same conversation, in the plan's
   project and branch, even when that isn't the chat's own conversation; so does any reply to the card. It runs in the
   chat's current mode, so it plans again while the chat is in Plan first
   (`prompt.plan_conversation`, [#1829](https://github.com/littlebearapps/untether/issues/1829)). A resume line or a `/<project>`, `@branch` or `/<engine>` in the message
   still decides, and any other message of yours, `/new`, `/ctx set`, `/ctx clear`, a new default engine or another permission mode in between
   ends it (a reply to the card still works). The message after that goes to the chat's conversation again. agy rewrites the plan (probed 2026-10-13: the same file, project untouched) and a new card appears.
7. **An older card once a newer message has arrived** ([#1299](https://github.com/littlebearapps/untether/issues/1299),
   [#1822](https://github.com/littlebearapps/untether/issues/1822)) is on hold: from its arrival in the chat (read off
   the arrival line and the queue: `loop.message_waiting`), through the pre-launch checks (`run_starting`), to the end
   of a plan turn (`turn_started(hold=True)`). A turn in another mode closes the card when it starts. A tap runs nothing, says `Antigravity is still working on your last message` and leaves the buttons
   (`antigravity.plan.tap_refused reason=planning`). How the turn ends decides the card:
   - A new plan card is posted: the old card loses its buttons and says `Replaced by a newer plan`.
   - The turn is cancelled, stopped, fails or writes no plan, and agy hadn't started writing a plan file: the old
     card works again.
   - agy had started writing a plan file (`antigravity.plan.superseded`) but no card came: the old card is closed
     (`No longer current`), because approving it could carry out the unfinished rewrite. After `/cancel` its buttons
     stay until it's tapped.

   **The approved run checks again right before it starts** (`approval_stands`): no turn and no newer plan on the
   conversation since the tap, and the plan file still has the approved text (a hash: agy reuses
   `implementation_plan.md`). Otherwise nothing runs: WARNING `antigravity.plan.approval_outdated`, the card reads
   `Approved, but not carried out`, and a message replies to the newer plan's card if there is one.
8. **No plan written** (the model answered instead): the answer is shown as usual with a one-line note that there
   is nothing to approve yet, or that the earlier plan still stands when its card is open
   (`antigravity.plan.no_artifact`).
9. **Cron and webhook runs** ([#835](https://github.com/littlebearapps/untether/issues/835)): nobody can approve,
   so the plan is posted and nothing runs. There is no card; the footer says
   `🔒 unattended (cron:…) · denied plan approval — nobody to approve`, with a hint the first time
   (`permission.unattended_deny`, `reason=plan_mode`). To let a cron make changes, give it
   `permission_mode = "workspace"`.

Limits:

- The approved run is Workspace: file edits in the project, no shell. agy keeps a conversation on the agent it
  started with, so there is no way to carry a plan out with a shell in the same conversation.
- A conversation that started in Full access keeps agy's default agent; a plan turn there may try to carry out the
  plan straight away. agy itself soft-denies the edits (no `accept-edits`), but send `/new` after switching Full
  access → Plan first. A shell call blocked in such a plan turn adds that `/new` hint to the Plan first notice
  ([#1060](https://github.com/littlebearapps/untether/issues/1060)).
- agy lets any mode write in temp folders, so a project under `/tmp` gets no such protection.
- A project that defines its own agents runs plan turns on agy's default agent, as Workspace does.
- "Stops by itself" is the model following agy's plan-mode instructions; agy doesn't enforce it beyond its normal
  permission checks, which block project writes in a plan run.

### The Workspace agent

A blocked tool ends an agy 1.3.x turn, and agy's default agent often opens with a shell command (`ls -la`), so a
Workspace reply used to be nothing but the blocked notice
([#1037](https://github.com/littlebearapps/untether/issues/1037)). agy has no per-run system prompt and no way to
take a tool away from its default agent, but a custom agent's `tools:` list is the model's whole toolset. So:

- Before a Workspace run Untether makes sure `~/.gemini/config/agents/untether-workspace/agent.md` (agy's
  user-level agent folder) holds its agent: file tools (`view_file`, `list_dir`, `find_by_name`,
  `grep_search`, `write_to_file`, `replace_file_content`, `multi_replace_file_content`), `ask_question` (R3-2, see
  [Questions](#questions)) and a short system prompt. Those are agy 1.3.x's names; agy 1.5.x maps the file tools to
  `read_file`, `write_file` and `edit_file` and has no list or search tool, so the prompt names the 1.5 tools and
  says the mode can't list or search the project ([#1368](https://github.com/littlebearapps/untether/issues/1368)).
  A changed file is rewritten (`antigravity.workspace_agent.installed`). The file does nothing unless an agy run
  names it.
- The run then passes `--agent=untether-workspace`. Full access never does.
- agy picks an agent by name and also loads agents from a project's `.agents/` folders, so a repo could ship its
  own `untether-workspace`. Untether doesn't try to recognise one, since that would mean reading agent files the way
  agy does. The rule is structural: if any `.agents/` agy loads for the run has an `agents`, `agents.json`, `plugins`
  or `plugins.json` entry (whatever is in it), Untether doesn't pass `--agent` (`reason=project_agents`), and that
  project runs Workspace on agy's default agent as before. Rules, skills, hooks and MCP config don't count. It fails
  closed (`reason=project_unchecked`) when `.agents` is a symlink, isn't a folder, can't be listed or has more than
  2,000 entries. The user-level agent folder is checked by entry name only (nothing under `~/.gemini` is opened): a
  second `untether-workspace` there (`reason=user_agent`), or anything beside Untether's `agent.md` in its folder
  (`reason=user_unchecked`), drops the flag too. Not covered: a user-level agent or plugin that declares the name
  inside a differently named file; that is the user's own configuration, not a project's.
- If the file can't be put in place (unwritable folder, or a symlink anywhere on the path), the run goes ahead
  without `--agent` and logs `antigravity.workspace_agent.unavailable` once per reason. That run behaves as before:
  a shell attempt ends the turn with the blocked notice.
- Asked for a shell command, the agent says it needs Full access; nothing is blocked, so there is no ⚠️ row. It
  can't delete or rename a file either (a "rename" is a copy). Its advice names both routes, since the one agent
  file serves every run: in a chat, `/config` → Permission mode → Full access, then `/new`; a cron gets Full access
  only from its own `permission_mode = "full"`, and a webhook never does
  ([#1055](https://github.com/littlebearapps/untether/issues/1055)). Nothing in an agy run says it was started
  by a cron, so a cron or webhook run in Workspace starts its prompt with one line from Untether saying it is a
  scheduled run and which route applies (the cron's own `permission_mode = "full"`, or the chat in Full access for
  a webhook); the log has `antigravity.prompt.scheduled_note`. Chat, Full access and Plan first runs don't get it.

!!! warning "A conversation keeps the agent it started with"
    agy ignores `--agent` on a resume and reports nothing about it in `init`. A conversation that started in
    Workspace has no shell tool even after the chat is switched to Full access, and one that started in Full
    access (or before this change) keeps agy's default agent in Workspace and Plan first. **After switching to or
    from Full access, send `/new`;** Workspace ↔ Plan first share the agent and need none. The `/config` toasts and
    page, `/planmode`, the agent's own text and the blocked notice all say so. Untether keeps no per-conversation record of this. Re-checked on agy 1.3.3 for
    [#1060](https://github.com/littlebearapps/untether/issues/1060): a Full access conversation resumed with `--agent=untether-workspace` still called
    `run_command` (blocked), while `init` reported `agent: untether-workspace` and the full tool list.

### When agy blocks a tool

A blocked tool doesn't fail in agy's stream: the step ends normally with no output, and the final event lists
`denied_actions`. Untether turns that into a row and an explanation:

- the step becomes `⚠️ Blocked: shell command (RunCommand) — <command>` (also `MCP tool`, `web fetch`,
  `browser action`, `protected file or one outside the project`);
- the final reply ends with a paragraph that depends on how the run started, for example in a chat:
  `⚠️ Antigravity was blocked from using a protected file or one outside the project — headless runs can't ask
  for approval, so it stopped there. To allow it: /config → Permission mode → Full access, then /new.` A cron is told to set
  `permission_mode = "full"` on the cron; a webhook is told it never gets Full access; in Full access the paragraph
  points at agy's own `permissions.deny` rules. Only a blocked shell command also gets
  `or add an allow rule such as command(git status) to agy's settings file`.

In Plan first a blocked write is plan mode itself: agy refuses every file change except the plan, inside the project
too, so the row reads `⚠️ Blocked: file change (WriteToFile)` and the paragraph says
`Plan first doesn't change files until you approve the plan.` A blocked read in Plan first is a file outside the
project, as in Workspace (reads inside the project go ahead), and is labelled that way
([#1073](https://github.com/littlebearapps/untether/issues/1073)).

With the Workspace agent a shell block is rare: it needs a conversation that began without the agent. When a
resumed run that named the agent still has a shell call blocked, that is what happened, so the paragraph says so
and asks for `/new` (or Full access) instead of "Full access, then /new" ([#1060](https://github.com/littlebearapps/untether/issues/1060)). Exact commands are the
reliable form of allow rule. agy 1.3.x stops the turn at the first blocked tool.

### agy hooks, plugins and MCP servers

No mode stops agy's own hooks, plugins, custom agents or `.agents/mcp_config.json` MCP servers from running their
commands: agy starts them without a tool call. A run can also write those files for the next run. Untether watches
for this, as a tripwire and not a sandbox:

- **First sight.** The first attended run in a project that carries such config shows `⚠️ This project has agy
  hooks, plugins or MCP servers that Untether doesn't manage (…). They run their own commands in every mode,
  including Workspace. Review them if you didn't add them.` The state is remembered per project in
  `antigravity_seen_config.json` beside `untether.toml`. Only a run started by a person's message records the
  config as seen. An `/at` or `/loop` re-fire still runs and shows the row, every time, but records nothing, so
  it can't release held crons while nobody is watching ([#1044](https://github.com/littlebearapps/untether/issues/1044)).
  When Untether's own agy plugin folder has changed, the row leaves its files out (the plugin-changed row reports
  them; the scan still tracks them) and is skipped when nothing else is left
  ([#1083](https://github.com/littlebearapps/untether/issues/1083)). The `antigravity.workspace_config_present` log
  line names the same paths as the row: a WARNING when anything else is listed, INFO with `paths=[]` when only the
  plugin's files changed (`antigravity.gate.plugin_changed` is that run's WARNING)
  ([#1110](https://github.com/littlebearapps/untether/issues/1110)).
- **Changed since someone looked.** A cron or webhook run is refused while the config differs from what an
  attended run last showed: `agy's workspace config changed since someone last ran Antigravity in this chat's
  project (…), so this scheduled run is held. The next message someone sends in the chat will run with the
  changed config and show what changed in a ⚠️ row; the schedule runs again after that. Check those files first
  if you didn't change them.` There is no preview: that next message runs agy, and so the changed hooks, before
  the row appears. Read the listed files on the host first if the change is unexpected. When Untether's own
  plugin (`untether-gate`) isn't what it installed, the scan tracks its files too, but that hold says so instead
  (`gate_plugin_held_message`): the gate check (`_gate_setup`) holds every scheduled run until the plugin is
  reinstalled, so a chat message doesn't release it
  ([#1078](https://github.com/littlebearapps/untether/issues/1078)).
- **Couldn't check.** If the check can't finish (too many files, unreadable files, links leading outside the
  project and home directory, a config file that isn't strict JSON, a custom agent whose front matter Untether
  can't read with certainty, a command or command path built from a variable), every attended run shows a ⚠️ row
  and scheduled runs are held until a check succeeds.
- **Changed during the run.** After the run Untether checks again and adds `⚠️ Antigravity changed … — agy (or
  another engine) will load it on the next run. Review it before sending another message.` This also covers files
  other engines act on: `.claude/`, `.mcp.json`, `.envrc`, `.github/workflows/`, `.git/hooks/`, `.git/config`,
  `.husky/`, `.vscode/tasks.json`, `.pre-commit-config.yaml`, `CLAUDE.md`, `AGENTS.md` and `GEMINI.md`. That part
  only warns; it never refuses a run. `.git/config` is there for `core.hooksPath`, `core.fsmonitor`, aliases and
  filters; ordinary git commands that write it (adding a remote, setting a branch's upstream) raise the same row.
  Claude Code's own worktrees under `.claude/worktrees/` are left out: each is a separate checkout with its own
  config, and walking them used to run the check out of time on every run
  ([#1051](https://github.com/littlebearapps/untether/issues/1051)).
- **Queued messages after a change.** When agy's own config changed during a Workspace or Plan first run (or the
  check after the run couldn't finish although the one before it did), messages Untether received before that run's
  final wait instead of starting: `⏸ Held: agy's config changed during a run (…). Check it first. Then tap Run
  anyway to start the held messages, or send a new message: it runs after them.` **Run anyway** on any held card
  starts that session's queue, in order. It covers only what its card shows, never another project's change: if a later Workspace or
  Plan first run in the project has found another change since, the queue is held again and the card lists every change
  so far. Tapping it doesn't check the files again, so an edit made outside a run isn't listed. The files named first are hooks, MCP servers and
  plugins. If Untether can't look up the project while a change is waiting, it holds the message and says so. **cancel** drops one message and `/new` drops them all. A run stopped with
  `/cancel` is checked too. When no answer said so (the run was cancelled, or its final never reached the chat) and no
  queued message's card does, one message names the files: `⚠️ agy's config changed during a run (…), and no answer
  said so.` If that can't be sent, it's still owed: the next message in the session is held once with a card, and a run
  nobody can release (a cron or webhook) tries the message again right before agy starts, then starts either way. One
  rule covers every Antigravity message, whether it was queued, resumes another conversation or starts a new one (also
  right after `/new`): while a run in that project is being stopped or checked, the message waits (30 seconds at most;
  **cancel** and `/new` still drop it); if the check found a change, it's held as above. A change is only found when the run that made it ends. So a new or
  another conversation started in the project while that run is still working isn't held: agy loads the changed config,
  and its card names agy's hooks, plugins and MCP servers only when that config hasn't been shown before, without saying
  that a run changed them. Ask me still refuses such config itself (see [Ask me](#untethers-agy-gate)). Each change is told once: a message sent within that second gets the held
  card instead of the notice, and one that arrived before the notice was delivered is
  held with a short card that points to it; a message sent after the notice runs. Only a message known to be in the chat counts (not an edit that a newer
  one replaced); a held card that can't be edited is sent as a new message, and every new message tries again. It works the same with live sessions on or off, and when nothing changed a queued
  message starts at once. Full access and Ask me runs never cause a hold (Full access already has a shell, and Ask me
  refuses changed config itself), but a message queued in either mode waits too when a Workspace or Plan first run in
  the same project caused one. The hold is kept in memory, like the queue (`antigravity/config_hold.py`).

What is tracked ([#1043](https://github.com/littlebearapps/untether/issues/1043)):

- Every file under each `.agents/` folder from the working directory up to the outermost git checkout above it
  (except the `skills/` and `rules/` instruction folders). A `.git` in a sub-folder, whether a folder, a worktree or
  submodule `gitdir:` file, or a stray file, never drops the `.agents/` of the repository around it. The project
  root itself is the nearest folder whose `.git` is a folder holding `HEAD` or a `gitdir:` file. An empty `.git`
  folder, such as the `/tmp/.git` Codex's Linux sandbox can leave behind, isn't a root
  ([#1477](https://github.com/littlebearapps/untether/issues/1477)).
- The scripts those manifests name by a literal path, wherever the name exists: beside the manifest, in the working
  directory, at the project root or at the outermost checkout. `.agents/settings.json` is read the same way.
- Custom agents in both layouts, `agents/<name>.md` and `agents/<name>/agent.md` (any `.md` below an `agents`
  folder): the plugin folders and manifests their `plugins:`, `hooks:` or `agents:` front matter points at.
- Folders a JSON manifest names. A bare name such as `"tools"` is followed like `"./tools"` when it sits directly
  under a `plugins`, `hooks`, `agents` or `mcp` key, or anywhere in `plugins.json` / `agents.json`; any other bare
  string is looked up beside its own manifest only, so a plugin called `docs` doesn't pull the project's `docs/`
  folder into the check.
- agy's user-level manifests under `~/.gemini/config/`, including agents in both layouts, by file size and
  timestamps only (Untether doesn't read them). The exceptions are Untether's own files, each by exact path and only
  as a regular file: `agents/untether-workspace/agent.md` (rewritten to Untether's text before every run that
  selects it), and the gate plugin's `plugins/untether-gate/plugin.json`, `hooks.json` and `.untether-managed`, left
  out only while all three are byte-identical to what this Untether version writes (its own files, the one thing
  the check reads under `~/.gemini`; a manifest that matches a changed `hooks.json` proves nothing, so then all
  three are tracked, see [Untether's agy gate](#untethers-agy-gate)). Anything else in or beside those folders, or a
  link in their place, is tracked.

Known limits:

- Only scripts named by a literal path are followed. Code reached indirectly (a package manager script, a module
  name, a `PATH` lookup, a download, a variable passed as an argument such as `sh $SCRIPT`) isn't tracked, and a
  folder passed to a hook or MCP command as an argument isn't walked. A command that is itself a variable or a
  substitution (`$RUNNER`, `` `cat cmd` ``) makes the check fail instead.
- Agent front matter is read line by line, not with a YAML parser. Plain `key: value` lines, block lists, comments
  and block scalars are followed. A `plugins`, `hooks`, `agents` or `mcp` key that is quoted, nested under another
  key or inside a flow mapping, and a value using an anchor, alias or tag, make the check fail ("couldn't check")
  instead of being read as nothing. Which of these shapes agy itself accepts is not verified.
- What agy loads is inferred from its documentation and probes, not asked of agy: whether it reads a project-level
  `settings.json`, how it resolves a bare name, and which `.git` it stops at are assumptions, each taken in the
  direction of checking more.
- User-level config is checked by timestamp, not content, and agy's own `settings.json` isn't part of the check
  because agy rewrites it itself. Both sit outside the project.
- The after-run check of other engines' files looks at the project root only, and for a worktree or submodule the
  real `hooks/` and `config` live outside the checkout and aren't watched. Config inside a Claude Code worktree
  (`.claude/worktrees/<name>/`) belongs to that worktree and is checked only when a run uses it as its project.
- Instruction files (`AGENTS.md`, `.agents/skills/`, `.agents/rules/`) steer the model but run nothing by
  themselves, so they don't hold scheduled runs. Root-level ones are in the after-run check.
- A process still writing after the check can change files before agy reads them; the after-run check reports it.

## Untether's agy gate

The transport for everything interactive on agy ([#980](https://github.com/littlebearapps/untether/issues/980),
phase 13): an opt-in agy plugin whose hooks talk to the run that started agy over a per-run Unix socket. Today it
carries **question buttons** (`ask_question`), **steer** ([#981](https://github.com/littlebearapps/untether/issues/981))
and, in [Ask me](#ask-me) only, **approval cards**. In Workspace, Plan first and Full access it changes nothing about
what agy may do: every other tool call gets no decision from Untether, so agy's own permission check decides exactly
as without the plugin.

### Install

`untether agy-gate install` (host-wide, never from Telegram, REVIEW-2 m3) stages `plugin.json`, `hooks.json` and
`.untether-managed` in a temp folder and runs `agy plugin validate` then `agy plugin install <folder>` (R3-1, agy's
own plugin manager; from agy 1.4.0 validate applies the loader's own rules, and the staged gate has no finding even
with `--strict`, pinned by the drift suite, [#1160](https://github.com/littlebearapps/untether/issues/1160); agy copies the folder to `~/.gemini/config/plugins/untether-gate/` and lists it in
`import_manifest.json`). `uninstall` runs `agy plugin uninstall untether-gate`. Both refuse a folder without
`.untether-managed` or with files edited since (`--force` overrides); `--wait-s` sets how long a question waits
(default 900 s; the hook's agy timeout is that plus 60 s). `status [--project <dir>] [--canary]` shows the install,
runs agy's own `-p /hooks` listing in a project (0 tokens), and with `--canary` sends one trivial turn (≈ 13 k tokens)
to prove the hooks run. Nothing else under `~/.gemini` is written. agy leaves an empty `plugins/` folder and
`import_manifest.json` behind after an uninstall (P-H0).

`hooks.json` registers one named group with three hooks:

```
PreToolUse (matcher "*", timeout wait + 60):
[ -n "$UNTETHER_AGY_GATE" ] || exit 0; [ -x "$UNTETHER_AGY_GATE_PY" ] || <missing>; out=$("$UNTETHER_AGY_GATE_PY" -I -m untether.antigravity.gate_hook PreToolUse) || <crashed>; printf '%s' "$out"
PreInvocation (15 s), Stop (15 s):
[ -n "$UNTETHER_AGY_GATE" ] || exit 0; [ -x "$UNTETHER_AGY_GATE_PY" ] || exit 0; exec "$UNTETHER_AGY_GATE_PY" -I -m untether.antigravity.gate_hook <Event>
```

`<missing>` is `{ printf '%s' '{"decision": "deny", "reason": "The Untether gate interpreter … was blocked. …"}'; exit 0; }`
and `<crashed>` the same with "The Untether gate hook failed before it could answer …". Plugin version 3
([#1476](https://github.com/littlebearapps/untether/issues/1476)): agy 1.5.25 lets a tool run when its `PreToolUse`
hook exits non-zero, times out or prints something that isn't a decision, so the shell keeps the Python hook's output
and prints it only when the hook exited 0; an import error, a crash or a kill prints the deny instead (exit 0), and
nothing a dead hook wrote reaches agy. Version 2 (security review 3 M3, 0.36.1rc4 to 0.36.2) `exec`ed the hook;
version 1 (0.36.1rc1–rc3) had no interpreter check. Both read as "not current", so Ask me refuses until
`untether agy-gate install` is run again. The shell guard means your own agy sessions (no marker) never start Python. The
interpreter comes from the env of the Untether instance that started agy, so instances sharing a `HOME` each run
their own code.

### Per run

1. **Precheck** (cached an hour per agy binary + version, plugin files, cwd, the planted-config digest and the stat
   of agy's user-level hook / plugin state files; a failure for five minutes): the plugin folder must hold exactly
   what this Untether version writes (byte compare with its own templates, never with the manifest) and agy must not
   have it disabled (`agy plugin disable`); then `agy -p /hooks` in the run's cwd must list one enabled
   `untether-gate` group sourced from the plugin folder with the three commands byte for byte and a long enough
   timeout. Other hook groups agy lists are recorded (`foreign_sources`) and so is a project that contains
   Untether's own code (`self_protect`); [Ask me](#ask-me) refuses on them. A failed precheck refuses an Ask me run
   and only turns questions and steer off for any other (`antigravity.gate.precheck_failed reason=…`): Workspace,
   Plan first and Full access don't rely on the gate.
2. **Socket.** Bound before agy starts at `$XDG_RUNTIME_DIR/untether/<inst8>/agy-<run12>.sock` (or
   `$TMPDIR/untether-<uid>/<inst8>/`), 0600 in 0700 folders whose owner and mode are verified; `<inst8>` hashes the
   instance's config path. Stale sockets of the same instance older than a minute with no listener are removed once
   per process. Unlinked when the run ends, on every path.
3. **Env, agy only.** `UNTETHER_AGY_GATE=1`, `UNTETHER_AGY_GATE_SOCK`, `UNTETHER_AGY_GATE_TOKEN` (32 random bytes,
   never logged — `token_len` only), `UNTETHER_AGY_GATE_PY`, `UNTETHER_AGY_GATE_DEADLINE_S`. Any `UNTETHER_AGY_GATE*`
   in Untether's own environment is dropped first, and the zero-token `-p` probes never carry them.
4. **Each hook call** connects, sends one line `{v, token, event, pid, ppid, payload}`, reads one line back. The
   server checks the token (constant time) and, on Linux, the peer (`SO_PEERCRED`): same uid, the request's `pid`
   equal to the peer's, a descendant of the agy pid this run spawned (set when agy's stdout is read; an Ask me run
   refuses every connection before that), and `/proc/<pid>/cmdline` exactly `[<Untether's interpreter>, -I, -m,
   untether.antigravity.gate_hook, <the event it sends>]` with that interpreter as `/proc/<pid>/exe` (security
   review 3 L1; `antigravity.gate.peer_refused why=lineage|command|interpreter|pid|no_agy_pid`). A refused peer gets
   no reply. `PreToolUse` fails **closed**: no socket, a bad reply or a timeout prints a `deny`; `ask` / `force_ask` /
   `permissionOverrides` / `overwrite` are never printed. `PreInvocation` and `Stop` fail open (`{}`). In Ask me an
   `ask_question` Untether can't read is denied (security review 3 L4), never left without a decision.

### Questions

A `PreToolUse` for `ask_question` from the run's conversation (or a known subagent's, P-H8) becomes the question
card through the engine-neutral registry ([#960](https://github.com/littlebearapps/untether/issues/960)): options are
agy's plain strings (at most four, 60 characters each), plus **Other (type reply)**; a text reply in the chat answers
too. The hook is held until the answer, which goes back as `{"decision":"deny","reason":"The user answered via
Telegram: \"…\". Use this answer and continue. …"}` (E3: agy shows the reason to the model and the turn carries on);
the card becomes `❓ answered: …`. No answer by the deadline: `deny` "No answer from the user in Telegram; use your
best judgement and say what you assumed." and `⏱️ No answer — agy carried on`. The hook going away (agy's own timeout,
agy stopped) withdraws the card. Cron and webhook runs are answered with the unattended text and no card; Ask mode
off answers "Questions are turned off in this chat …". At most 20 cards a minute per run. The question step itself
arrives as `step_type: unknown` (`ERROR` when answered, `DONE` when skipped) and is not shown.

The Workspace agent has `ask_question` since R3-2: without the gate (no plugin, or a run whose precheck failed) agy
skips the unanswered question and the turn goes on (probed on agy 1.3.4, n = 2).

A subagent's question (Ask me and Full access only: the Workspace agent has no subagent tool) goes through the same
hook. Without the gate, agy before 1.3.6 lost it and left the subagent waiting until the stall watchdog; agy 1.3.6
skips it in headless runs, so the subagent carries on ([#1156](https://github.com/littlebearapps/untether/issues/1156)).
In agy 1.6.1 a subagent no longer has `ask_question` at all, so it can't ask: the gate only sees its `send_message` to
the parent, no card appears, and the parent has to ask instead
([#1698](https://github.com/littlebearapps/untether/issues/1698)).

### Steer

With Follow-up = steer (or `/steer <text>`), a message for a chat whose agy run is in flight and hasn't sent its
result is queued on the run (`live_sessions.steer_backend`: the steer-only target for a one-shot run, or the
`_AgyLive` backend for a warm process, which hands it to the same gate queue) and acknowledged
`↪️ Steered into the current run.` The next `PreInvocation` for the run's own conversation (never a subagent's)
answers `{"injectSteps":[{"userMessage":"Message from the user, sent via Telegram while you were working: …"}]}`,
at most eight per call (`antigravity.steer.injected`). Each injected message appears as one `user_input` step
(P-H10); that step marks it delivered (`antigravity.steer.delivered step=<n>`) and adds a
`↪️ steer received: …` row; it never starts a turn. A steer still queued or not seen when agy sends its result gets
the bridge's `⚠️ The session ended before this message ran — please send it again.` (so does `/cancel`), logged as
`antigravity.steer.not_run` ([#1083](https://github.com/littlebearapps/untether/issues/1083); Claude's equivalent is
`claude.live_session.followup_not_run`). In a warm process the steer window opens at each turn's `user_input` step
and closes at that turn's `result`, so a steer only ever reaches the turn that is running.

While agy has ended its turn but holds its result for [background work](#background-commands), there is no model call
to inject into: the steer is read at the first one after that work ends (a hold can last more than 30 minutes). `Stop` with
`fullyIdle: false` tells Untether about the hold, so the reply is then `↪️ Sent to the current run. Antigravity is
waiting for its background work and reads this when that finishes.`
([#1723](https://github.com/littlebearapps/untether/issues/1723)).

### Liveness, tripwire, `Stop`

`PreInvocation` fires before every model call, so a model step (`agent_response`, `tool`, `subagent`, `finish`) with
no `PreInvocation` before it means the hooks don't run: `antigravity.gate.not_running`, and steer is off for the run.
Each parent-stream tool step must get its `PreToolUse` within 3 s (`antigravity.gate.tripwire`, INFO). Both stop the
run (ERROR, SIGTERM) only in [Ask me](#ask-me), whose safety rests on the gate: the final then says "Telegram
approvals aren't running for this agy run …" or "… stopped responding during this agy run …". Duplicate `(conversationId, stepIdx)` requests are refused (`antigravity.gate.duplicate_request`, P-H15).
`Stop` with `fullyIdle: false` changes the `⏳ background` block's last line to say agy has finished its turn and is
waiting for background work (#1061).

Same-uid caveat (narrowed, not closed): agy's tool processes inherit its env (agy 1.3.4 can't keep variables from
them) and are agy's direct children, so a command the user already allowed could read the socket path and token and
exec the hook's own command line to pass the peer check. It can only *ask* (a spoofed question or approval card, a
drained steer queue, a pre-claimed step number, a used-up card budget), never grant itself a tool. See [Security](../../../how-to/security.md#antigravity-telegram-questions-and-steer).

## Live sessions

[#977](https://github.com/littlebearapps/untether/issues/977), 0.36.2rc6. **Opt-in, off by default:**
`live_sessions = true` under `[antigravity]` (or `[engines.antigravity]`). With `watch_config = true` it
hot-reloads: the next run reads it, and a process already warm closes at its next follow-up (once idle,
`options_changed`, [#1479](https://github.com/littlebearapps/untether/issues/1479)), which then runs one-shot. Otherwise restart Untether.

With the switch on, a Workspace or Full access chat run keeps its `agy` process after the answer, with stdin open.
A follow-up sent while it is idle is written to that stdin as another `{"event":"user",…}` line, so it runs as the
next turn of the same process. It skips the spawn, Untether's pre-run checks (only the planted-config re-scan runs
again) and agy's start-up to `init` (1.7–1.9 s on agy 1.5.17); a short reply took 3.2 s warm against about 10 s cold
on the dev bot. It replies to its own message with `✓ turn complete` in the footer. This is agy's own
`--input-format stream-json` behaviour (see the register); the argv is unchanged.

**Which runs go warm** (decided per spawn, `antigravity.live_session.eligible warm=<bool> reason=<first failed
check>`):

| Run | Warm? | `reason` |
|---|---|---|
| Workspace or Full access, attended | Yes | `ok` |
| Switch off (the default) | No | none: no `eligible` line is logged |
| Ask me | No: its safety rests on per-run liveness, the stepIdx tripwire and the approval timers | `mode_ask` |
| Plan first | No: Approve resumes under a different `--mode` anyway | `mode_plan` |
| Cron or webhook | No: nothing to keep warm | `unattended` |
| `/compact` | No: it needs a process without `--disable-slash-commands` | `compact` |
| Ask me under a trusted config (#1032) | No: trust is per run and the post-run re-scan revokes it (in practice `mode_ask` fails first) | `trusted_config` |

**Turns.** The first `result` is the run's only `CompletedEvent`. Each later turn is
`TurnEvent(started)` at its `user_input` step (`antigravity.live_session.turn_started`), the usual actions, and
`TurnEvent(completed)` at its `result`. Per-turn state resets at each turn (answer text, held blocked steps,
background map, footer tokens from that turn's own `agent_response` steps); `step_index` keeps counting. A
follow-up is written only between turns and after the turn's planted-config re-scan
(`antigravity.live_session.written`, then `antigravity.live_session.injected` from the bridge). A line written
mid-turn would only be queued by agy, so Untether never does that; a steer still goes through the gate. A message
queued during any turn, the first included (#1737), is written as soon as that turn and its re-scan are done.

**Closing.** Each close ends stdin and waits for exit code 0 (SIGTERM after a grace,
`antigravity.live_session.close_escalated`); the log pair is `antigravity.live_session.closing reason=<r>` and
`antigravity.live_session.closed reason=<r> turns=<n>`. Nothing is quarantined, and the next message resumes the
same conversation with `--conversation=<id>`. Idle and option closes post nothing in the chat.

| `reason` | When |
|---|---|
| `idle_no_tasks` | Idle for `[watchdog] post_result_limbo_grace` (60 s), the same grace Claude uses |
| `abs_cap` | `[watchdog] live_session_max_s` from spawn, deferred to the turn boundary (`antigravity.live_session.abs_cap_deferred`) |
| `options_changed` | The chat's model, effort, permission mode or project changed (a project change also logs `antigravity.live_session.context_changed`), or `[antigravity] permission_mode`, `model`, `cmd` or `live_sessions` was hot-reloaded (the last three compared with the settings `build_runner` recorded, `live.SPAWN_SETTINGS`, [#1479](https://github.com/littlebearapps/untether/issues/1479)): the warm process closes before the follow-up, which spawns with the new options. The options are checked when the follow-up is queued and again just before the write, so a switch to Ask me or Plan first while the follow-up waits for a turn to end never runs in the warm process. A steer gets the same comparison with what its run started with (`GateRun.run_options`, one-shot runs too) and queues on a mismatch ([#1824](https://github.com/littlebearapps/untether/issues/1824)) |
| `config_changed` | The planted-config re-scan after a turn (or before a follow-up) found a change: the ⚠️ rows show and the process closes, because agy loaded its hooks, plugins and agents at spawn |
| `start_failed` | agy refused to start, for example on an unknown model: the chat gets the error, and nothing is logged as a crash ([#1770](https://github.com/littlebearapps/untether/issues/1770)) |
| `gate_not_ready` | The run's gate stopped answering between turns |
| `continue` | `/continue` in the same directory closes the idle process before it resolves, so two `agy` processes never hold the conversation |
| `compact` | `/compact` closes the idle process and runs one-shot |
| (the command's own) | `/new`, an idle `/cancel` and drain at shutdown close it as they close a Claude live session |

`/cancel` **during** a warm turn stops the process (SIGTERM, as for a one-shot run: agy has no turn-only interrupt);
the final reads `cancelled`, the conversation is kept, and the next message resumes cold. An idle process that exits
without Untether asking gets the engine-named died notice (`antigravity.live_session.died_unexpectedly`).

**A prompt cancelled before agy answered it** ([#1841](https://github.com/littlebearapps/untether/issues/1841), one-shot runs too). agy
saves a prompt before its model sees it, and the next turn carries it out. So when a run ends with its last prompt
written and no model step after it, Untether remembers the conversation in `antigravity_cancelled.json` beside
`untether.toml`, and the next prompt there starts with one line: `[From Untether: the user cancelled every earlier message in
this conversation that you haven't answered. …]`. The mark goes once the model has started on that prompt. It survives a
restart, a resume line and `/continue`; `/new` starts another conversation, so nothing is added there. `/compact` goes out as it is
and leaves the mark. A prompt the model had already started on gets no line, as agy doesn't repeat those, unless a command, timer or
subagent of it was still running at the stop ([#1926](https://github.com/littlebearapps/untether/issues/1926)): agy tells the model at the
next start that the work has ended, and it goes on with a "when it finishes or stops, …". Log events:
`antigravity.cancelled_prompt.marked` (`saved=false`: the file couldn't be written, so the mark is kept in memory and
written with the next change) and `.noted`.

**Gate.** The run's `GateRun` stays open for the process lifetime and closes when it exits; questions and held
blocked steps are per turn. Steer works as in [Steer](#steer).

**RAM.** A warm `agy` holds about 260–290 MB (agy 1.5.17). `idle_live_session_counts()` includes warm agy processes, so
the pre-spawn RAM guard counts them.

**Terminal fork caveat.** While a chat's process is warm, Untether routes that chat's follow-ups and `/continue` to it
and holds the conversation's session lock, but it can't see a terminal. Running `agy --conversation <id>` (or `-r`) on
the same conversation from a shell while the Telegram process is warm gives two processes writing one conversation.
Wait for the idle close (60 s after the last answer), or send `/cancel` in the chat first.

Live check 2026-11-27 (dev bot, agy 1.5.18, rows AG-62 to AG-69 in
[integration testing](../../integration-testing.md#antigravity-live-sessions-977)): two prompts gave one spawn and a
3.2 s second answer; idle close at 60 s with rc 0 and no process left; model change, `/cancel`, steer, `/continue`,
`/compact`, Ask me, Plan first and a cron all behaved as above.

## Errors

Every failure ends in one message. Classes where agy would otherwise wait or retry forever are stopped on the
stderr line that announces them (SIGTERM, then SIGKILL after 3 s). The saved session and any partial answer are
kept.

| agy stderr line (matched case-insensitively on the first 4 KiB) | Untether's reply |
|---|---|
| starts with `authentication required`, `error: authentication required` or `waiting for authentication` | `Antigravity CLI isn't signed in on this host — agy wanted a browser sign-in, which a bot can't complete. …`, ending with a link to the sign-in guide, plus a hint naming the API-key and Enterprise routes |
| contains `verify your account`, or `terms of service` with `block`, `appeal`, `violat` or `suspend` | `Google is asking this account to verify itself or appeal a Terms of Service block. Sign in with agy in a terminal on the host to see Google's link. Untether won't retry.` |
| contains `individual quota reached` or `third-party quota reached` (agy 1.5.32+; the phrase is in the 1.6.4 binary, but the real line hasn't been seen, [#1752](https://github.com/littlebearapps/untether/issues/1752)) | `This Antigravity quota is used up. /usage shows when each group resets; Untether won't retry.` |
| contains `ai credits balance is too low` | `Antigravity's AI credits balance is too low to continue. Top up or wait for the quota reset (/usage).` |
| starts with `warning: conversation "` or `error: conversation "` and contains `" not found` | The "conversation no longer exists" reply above; the saved session is cleared |

agy 1.5.20 and later also report an unknown conversation as an `ERROR` result whose `error` is
`conversation "<id>" not found`; Untether treats it the same way, whichever arrives first
([#1471](https://github.com/littlebearapps/untether/issues/1471)).

The sign-in and the `warning:` unknown-conversation lines were captured from agy 1.3.x, the `error:` form from 1.5.25. The account, quota and credits wording
comes from agy's changelog and hasn't been seen live; if agy words one differently, that run falls back to the
ordinary error or stall handling.

The sign-in prefixes must start the line, so an MCP server's own "authentication required" chatter can't stop a
run. On agy 1.3.2 a signed-out run ends by itself in about 6 seconds with `authentication failed or timed out`,
which maps to the same sign-in reply; the stderr match is the backstop for versions that wait.

Other lines Untether notes without stopping the run:

| agy stderr line | Effect |
|---|---|
| `AGY_ERROR: {json}` | Parsed defensively (16 KiB limit; the key names are undocumented). If agy exits 3 with no result: `agy reported a model/agent error (<status>, retryable=<true/false/unknown>; …)`. A result that arrived first still wins |
| contains `flags provided but not defined` (exit 2) | agy rejected a flag: `antigravity.argv.rejected` is logged and the reply carries the version-mismatch hint |
| starts with `warning: unrecognized --mode value` | Logged once as `antigravity.mode.rejected` |
| starts with `[agy] print timeout after` | Logged once as `antigravity.print_timeout`. With `max_elapsed_s` set, this line before or just after `SUCCESS` means a time-limit stop. So does `AGY_ERROR` with status `DEADLINE_EXCEEDED`, which is all agy 1.6.4 writes when its turn has ended and a command still runs ([#1890](https://github.com/littlebearapps/untether/issues/1890)) |
| starts with `jetski: no output produced`, `warning: ignoring unsupported stream input` | Noted at debug level |

Result statuses: `SUCCESS` is the answer; `ERROR` with `interrupted` is `Antigravity was interrupted — the
conversation can be resumed by replying to its resume line.`; any other `ERROR` shows agy's text, trimmed to three
lines; `CANCELED`, `WAITING` or a status a newer agy adds becomes `antigravity ended with status <status>: …`.

**Redaction.** A signed-out agy prints a Google sign-in URL carrying one-time secrets. Every piece of agy text
that reaches Telegram or a log at INFO or above passes through one redaction step first: whole URLs, bearer and
Google tokens, query-string-shaped text, secret-looking `key=value` pairs and absolute paths are replaced. Raw
stderr lines are logged at DEBUG only.

## Tokens and `/usage`

- agy reports tokens, not a cost. Its `usage` is a running total for the whole conversation, so Untether records
  each run's difference: the footer shows this run's tokens, and `/usage` shows the session total and the last
  run. Each run also adds up its own model calls (the `usage` on its `agent_response` steps, which matches the
  difference exactly), and the footer uses that figure ([#1062](https://github.com/littlebearapps/untether/issues/1062)): the first reply after a cancelled run
  shows only its own tokens, although agy's running total also holds the cancelled run's. Only a run with no
  per-step usage falls back to the difference, and the first one Untether sees of a conversation started elsewhere
  is then labelled "thread total".
- `/usage` in an Antigravity chat shows agy's own quota groups (for example a 5-hour and a weekly limit per model
  group, each with a bar, percentage used and reset time), then the last session's token totals. The groups are
  separate pools and are shown separately.
- The quota is fetched only when you send `/usage`, with a zero-token `agy -p /usage`, cached for 60 seconds. Runs
  never fetch it. `/usage debug` adds cache age, the last error kind, the CLI path and the agy version.
- Under the quota groups `/usage` shows `AI credits: 2,500 remaining` from a zero-token `agy -p /credits`, cached
  for 5 minutes, with agy's own top-up link when that link is an `https://antigravity.google/` address ([#979](https://github.com/littlebearapps/untether/issues/979)).
  It is asked only after the quota was read. If it can't be read, that is one line
  (`AI credits: couldn't read (timeout).`) and the rest of `/usage` still shows; a signed-out agy or an answer
  without a balance shows no credits line.
- Cost budgets (`[cost_budget]`) count dollars, so they never trip for Antigravity.

### Quota line under an answer

An Antigravity final can end with a quota line, on the same switch as Claude's: `[footer]
show_subscription_usage` or `/config` → **Cost & usage** → **Subscription usage** ([#979](https://github.com/littlebearapps/untether/issues/979)).

- With the switch on, each quota group gets a line such as `⚡ Gemini Models 5h: 12% | wk: 3%`. A limit at 50 % or
  more also shows the time to its reset.
- With it off, a group shows only once one of its limits is at 70 % or more: `⚡` from 70 %, `⚠️` from 90 %, and
  `🛑 Gemini Models 5h limit hit — resets in 1h 14m` at 100 %. Either limit of a group can trigger it.
- **The line never starts agy.** It is built from what your last `/usage` fetched, and only while that is under 15
  minutes old; a figure more than a minute old says so (`· 9m ago`). With nothing recent there is no line, so send
  `/usage` to see current numbers. A run never waits on a quota check.

`/stats auth` adds a line for Antigravity, for example `antigravity: ℹ️ set to use Google sign-in` (or `a Gemini
API key`, or `Enterprise ADC`). It is the route agy is set to use, read from the `agy -p /config` answer a run
already cached. It does not start agy and does not test the sign-in, and it is there only while that answer is
cached: for an hour after a run fetched it, so not straight after a restart.

## Context use (`~N% ctx`)

The header of an Antigravity progress message and final can end with `~N% ctx`, for example
`done · antigravity · 1m 36s · step 10 · ~3% ctx` ([#979](https://github.com/littlebearapps/untether/issues/979)). It uses the same header path and the same switch as
Claude's figure (`[progress] show_context_usage`). The `~` is there because it is not a number agy reports.

**What the figure is.** The tokens the model read on its latest call, divided by the context window Google
publishes for that model:

- *Tokens read*: `input_tokens` + `cache_read_tokens` of the turn's most recent finished model call (the `usage` on
  an `agent_response` step). Untether does not use the `usage` on `result` for this. That one adds up every model
  call of the turn and, on a resumed conversation, the earlier turns as well: one probe turn made five calls of
  7,902 to 9,501 input tokens and reported 42,593; the next turn on the same conversation ended on a call of 11,290
  and reported 84,958.
- *Window*: a small table in Untether, because agy reports no window in a run (see the register below). It holds only
  figures read from Google's own model pages. Where two of them disagree, the smaller one is used, because a percentage
  that reads low hides a conversation that is nearly full:

| agy model id (any effort suffix) | Window used | Where the figure is from |
|---|---|---|
| `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.6-flash` | 1,048,576 | Gemini API model pages (input token limit) |
| `gemini-3.1-pro` | 1,048,576 | The page for the API model `gemini-3.1-pro-preview`. That agy's `gemini-3.1-pro` is that model is assumed from the name |
| `claude-opus-5-5`, `claude-sonnet-5-5` | 1,000,000 | Google Cloud's pages for its hosted Claude models |
| `gpt-oss-120b` | 131,072 | Google Cloud's page for its hosted `gpt-oss-120b` |
| `gemini-4-carbon`, `gemini-4-hydrogen` | 1,048,576 | Google AI Studio's "What's new in Gemini 4 Carbon" and "… Neon" pages, read 2026-12-06: one window shared by input, thinking and output ([#1475](https://github.com/littlebearapps/untether/issues/1475); agy 1.5.25 lists only these Gemini models). agy 1.6.4 gives the same figure for each |
| `gemini-4-neon`, `gemini-helium`, `gemini-pro-orchestrator`, `gemini-pro-orchestrator-neon` | 512,000 | Google's [Antigravity models page](https://antigravity.google/docs/models/), read 2026-12-26: "Up to 512K tokens" for Neon and Helium ([#1749](https://github.com/littlebearapps/untether/issues/1749)). It names no window for the Orchestrator ids; Helium is their default executor, in the same conversation |

**When it is shown.**

| Situation | Header |
|---|---|
| The chat has a model set (`/model set <id>` or `[antigravity] model`), and it is in the table | `~N% ctx` |
| No model is set, so agy uses its own default | No percentage. agy names the model in its output only when Untether passed `--model`, and Untether shows nothing rather than assume which model ran |
| The model isn't in the table | No percentage. Untether never guesses a window or falls back to a default |
| A resumed conversation, model set | `~N% ctx`, from the latest call, so it covers the earlier turns too |
| agy older than 1.3.2 | No percentage (it doesn't name the model) |
| `[progress] show_context_usage = false` | No percentage |

**Read it with these limits in mind.**

- The 512,000 for Neon, Helium and the Orchestrator ids is deliberately cautious: agy 1.6.4's own status line (and
  Google's API pages) say about 1M, while Google's Antigravity page says up to 512K
  ([#1749](https://github.com/littlebearapps/untether/issues/1749)). If 1M is right, their percentage reads about twice
  what it should, and a very long conversation shows 100 %. For Carbon and Hydrogen no Google page says what window
  Antigravity itself gives a conversation.
- agy compacts a conversation on its own schedule. Its binary carries a checkpoint setting around 256,000 tokens,
  which is not verified (`AGY_CLI_AUTO_COMPACT_OVERRIDE` changes it). On a 1,048,576 window that would be about 24 %,
  so the figure may never get high, and a low figure does not mean compaction is far off. agy does say when it
  compacts: a `DONE` `checkpoint` step mid-turn (probe 1182-0, agy 1.5.17). Untether shows no row for it, but counts
  it in the header (`~5% ctx (1)`, see [Compaction count](#compaction-count)); after one, the figure drops. A
  [`/compact`](#compact) is confirmed in its own final.
- A trivial Workspace turn reads about 7,000 tokens, so most chats on a Gemini model show `~1% ctx`.
- A subagent's own calls aren't in the parent's output, so they aren't counted.
- The cache-read part comes from one agy 1.3.1 capture (7,312 input + 8,127 cached, between calls of 14,580 and
  15,860). Every 1.3.3 capture so far reports 0 cached tokens.

## `/compact`

`/compact` in an Antigravity chat runs agy's own compaction on the chat's conversation
([#1114](https://github.com/littlebearapps/untether/issues/1114)). It is the only agy slash command Untether passes
through; every other run keeps `--disable-slash-commands`.

**Versions.** agy compacts headlessly from 1.3.5 to 1.5.18 (the last version seen doing it). From 1.5.25 on
(checked on 1.5.25, 1.5.27, 1.6.1, 1.6.2 and 1.6.4, the latest on 2026-12-24) agy's print mode no longer offers `/compact`, so
Untether refuses it before starting anything (below, [#1472](https://github.com/littlebearapps/untether/issues/1472),
[#1690](https://github.com/littlebearapps/untether/issues/1690)). 1.5.19 to 1.5.24 weren't checked; the `/help` probe
decides for them. On those versions you can still compact natively:

- let agy compact on its own as the conversation fills (each one is counted in the header, see
  [Compaction count](#compaction-count));
- run `/compact` in agy's interactive terminal on the host: `agy --conversation <id>` with the id from the chat's
  resume line, then `/compact` (agy 1.6.1 answers `Conversation compacted · N steps summarized · context …`), quit,
  and carry on in Telegram, which resumes the same conversation. Do it while the chat is idle, so only one agy works on
  the conversation;
- or send `/new` for a fresh conversation.

`agy conversations compact` is not a substitute: it shrinks idle conversation files on disk and leaves the context
unchanged.

- **Which messages count.** `/compact`, `/compact@<bot>` (Telegram adds the bot name in groups) and
  `/compact <message>`, after the reply context is added and before anything else
  (`utils/antigravity_argv.native_compact_prompt`). Lower case only; `/compacting` or `please /compact` are ordinary
  text.
- **The run.** An ordinary resumed run (`--conversation=<id>`, the chat's model, effort and permission-mode flags)
  without `--disable-slash-commands`. stdin carries `/compact` (or `/compact <message>`) alone: no preamble
  (`preamble.skipped reason=native_command`), no #1055 scheduled-run note and no Plan first `Task:` escape, any of
  which would make it text again. A Plan first run skips the plan bookkeeping and the plan review card.
- **The confirmation.** agy writes a `system_message` step and a `checkpoint` step, then a `SUCCESS` result with an
  empty `response` and no new tokens. A `checkpoint` step plus `SUCCESS` sets `usage["compaction"]`
  (`trigger: manual`, `manual_success: true`), the marker Claude's `/compact` uses ([#819](https://github.com/littlebearapps/untether/issues/819)),
  so the final is `🗜️ Context compacted (manual)` with status `done`. agy reports no before and after sizes, so
  there is no token figure. With `/compact <message>` the answer follows a `🗜️ Context compacted.` line. A
  `SUCCESS` with no `checkpoint` claims nothing (`antigravity.compact.unconfirmed`, WARNING): `Antigravity finished
  /compact without reporting a compaction, so the conversation may not have been compacted. Send /compact again, or
  /new for a fresh conversation.` A failed result is an
  ordinary error.
- **agy without a headless `/compact`** ([#1472](https://github.com/littlebearapps/untether/issues/1472)). agy
  1.5.25 and later (1.6.4 included) hand `/compact` to the model as an ordinary prompt. So on an agy newer than
  1.5.18 (the last one seen compacting headlessly) Untether first asks agy which commands it answers in print mode (a zero-token
  `agy -p /help`, 10 second limit, remembered per agy binary) and sends `/compact` only if `compact` is listed.
  Otherwise nothing starts: `Compaction isn't available: this Antigravity CLI version doesn't offer /compact to
  Untether, so nothing was sent. agy still compacts long conversations on its own.`, a plain reply
  (`prespawn_blocked=compact_unavailable`, `antigravity.compact.unavailable`); the saved conversation is kept. If `/help` can't be read
  (`antigravity.help.probe_failed`, WARNING), `/compact` is sent as before and an unconfirmed result says so.
- **No conversation.** With no saved conversation in this project (a new chat, or after `/new`) nothing starts:
  `Nothing to compact: this chat has no Antigravity conversation in this project yet. Send a normal message to start one.`, a
  plain reply like `/continue`'s (`prespawn_blocked=compact_no_conversation`, `antigravity.compact.no_conversation`).
- **While a run is working** it waits like any follow-up and runs on the same conversation when that run ends,
  the way every command queues. It is never steered (`steer.skipped reason=native_command`), because a steered
  `/compact` is injected into the running turn as text.
- Logs: `antigravity.compact.passthrough` at the start of the run, `antigravity.compact.done` on the confirmation.

### Compaction count

([#1182](https://github.com/littlebearapps/untether/issues/1182)) Every `DONE` `checkpoint` step is one compaction,
whether a `/compact` run wrote it or agy compacted on its own. Probe 1182-0 (agy 1.5.17, 2026-11-26,
`AGY_CLI_AUTO_COMPACT_OVERRIDE=20K`) saw an ordinary `-p` turn emit one mid-turn, right after a large `read_file`
output, carrying the summarisation call's own `usage`, and then answer normally; a `/compact` checkpoint has no
`usage`. No other step type appeared. The runner emits a `telemetry` event (`antigravity.compaction.<step_index>`,
`detail["compaction"] = True`, no row) and logs `antigravity.compaction step_index= manual=`; the bridge counts it per
conversation in `session_costs.json` and the header reads `~N% ctx (1)` (or `🗜️ 1` with no model set). An `ERROR`
checkpoint isn't counted. One automatic compaction was observed, not two in a row; if agy ever writes a checkpoint
for anything else, it would be counted too.

## `/export`

`/export` works in an Antigravity chat as it does for every engine: it renders what Untether itself saw of the
session (the commands, file changes and answers), kept in memory. Past 20 sessions the least recently
active are dropped, except any still running and each chat's latest per engine (up to 100 of those) ([#1789](https://github.com/littlebearapps/untether/issues/1789)). Its
`Model:` line is the model the chat set (`--model`, which agy echoes as `init.model`). With none set, agy names no
model in its stream, so the export has no `Model:` line ([#1058](https://github.com/littlebearapps/untether/issues/1058), [#1410](https://github.com/littlebearapps/untether/issues/1410)).
Its `**Usage:**` line labels each figure's scope: the duration is the last run's, the tokens are agy's running
conversation total, e.g. `38.4s (last run) · 24263 in / 303 out tokens (thread total)` ([#1158](https://github.com/littlebearapps/untether/issues/1158)).

- **It is empty after Untether restarts**, and it never includes turns you ran in a terminal. See
  [Export sessions](../../../how-to/export-sessions.md).
- Untether does not read agy's own transcript, which is
  `~/.gemini/antigravity-cli/brain/<conversation id>/.system_generated/logs/transcript_full.jsonl` (not
  `transcript.jsonl`, as agy's hook docs and [#979](https://github.com/littlebearapps/untether/issues/979)'s first description say). An export built from that file would
  survive a restart; it was left out for now because it means reading a private agy file that also holds whole
  file contents.

## Effort

`/config` → **Effort** offers the levels `agy --effort` takes (`low`, `medium`, `high`, `xhigh`, `max`), passed as
`--effort`. Which of them a model accepts varies (agy 1.5.25: Gemini 4 Neon and Hydrogen take `low` to `xhigh`,
Carbon `low` to `high`; [#1475](https://github.com/littlebearapps/untether/issues/1475)), so when the Effort page
opens Untether asks agy with a zero-token `agy -p /effort [--model=<model>]` (10 second limit, remembered per agy
binary and model) and shows only the levels that model takes. A model with a fixed effort shows no level buttons.
If agy can't be asked, the page shows `low`, `medium` and `high` with a note. An answer agy gives with no readable
result is asked once more after 1.5 seconds before the page gives up, and `antigravity.effort.probe_failed` logs agy's
exit code and a short redacted `result_error` and stderr excerpt
([#1507](https://github.com/littlebearapps/untether/issues/1507)).

- A level the model is known to refuse is dropped for that run, with `⚠️ Effort <level> isn't available for
  <model>, so agy used its default`.
- No check runs per message. On a model whose Effort page you haven't opened, a refused level makes agy exit with
  an error and the hint `That effort level isn't available for this Antigravity model — pick another in /config →
  Effort, or use a model id without an effort suffix.`
- A model id that already names its effort (ending `-low`, `-medium`, `-high` …) is passed without `--effort`.
- The footer shows model · effort · mode, for example `🏷 gemini-4-hydrogen · high · workspace`.

Run `agy models` on the host for the model list. Untether never reads agy's settings file to guess a default.

## Background commands

agy sends one answer per run and holds it until background commands and timers finish. agy 1.2.9 gave up after 30
minutes; 1.6.4 held an answer for 34 minutes and then sent it ([#1831](https://github.com/littlebearapps/untether/issues/1831)). While it waits:

- the progress message lists what is still running in a `⏳ background (N)` block (see below);
- a shell command that counts as background is also retitled `⏳ background: <command>` on the next line agy
  prints;
- where a stall warning would otherwise appear, the progress message shows `⏳ Antigravity is waiting for 1 background task
  (N min) — agy holds its answer until they finish.` The run is not auto-cancelled while
  that shows (`subprocess.background_wait` in the logs, stall reason `background_waiting`; see "How long Untether waits" below);
- when the run ends or is cancelled, Untether also stops the child processes it saw agy start;
- the `⏳ background` block ends with `agy sends its answer when this work finishes`
  ([#1061](https://github.com/littlebearapps/untether/issues/1061)). agy prints nothing while it holds its answer, and when it is stopped during the hold its
  `result.response` is empty even though the answer's model call ran (agy 1.3.3), so the answer can't be shown from
  the stream. A `/cancel` while a listed task is still running adds a note to the cancelled message: the answer
  wasn't shown and the conversation kept it (a resumed "repeat your previous answer" returns it word for word). The
  answer text would need agy's transcript file, which Untether doesn't read.

**How long Untether waits** ([#1831](https://github.com/littlebearapps/untether/issues/1831)). With Untether's agy plugin
installed, agy says itself that it has ended its turn and is waiting (`Stop` with `fullyIdle: false`), and Untether leaves
the run alone for as long as that holds and something is listed as running, up to 4 hours after agy's last line or hook
(then the limits below apply, in case agy went silent for good). Without the plugin there is no such signal, and
a foreground command that hangs looks the same. So every running shell command counts as background work for 31 minutes;
after that ordinary stall warnings start, and a run whose processes use no CPU is cancelled at about 57 minutes, which
loses the held answer. One common hang is gone from agy 1.3.6: it sets `GIT_EDITOR`,
`HGEDITOR` and `JJ_EDITOR` to `false` for the agent's commands, so a `git commit` without `-m` fails at once instead
of waiting for an editor nobody can see ([#1156](https://github.com/littlebearapps/untether/issues/1156)).

### Background tasks and subagents in the status panel

Since 0.36.1 ([#978](https://github.com/littlebearapps/untether/issues/978)) the same `⏳ background (N)` block
that Claude runs use shows agy's work, one row each with its elapsed time, and `/ping` counts them:

| Row | From | Shown | Ends |
|---|---|---|---|
| `🐚 <command>` | a `run_command` step | once the command counts as background (next paragraph) | when its step ends |
| `🐚 timer (20s)` | a `schedule` step | at once: agy keeps the step open for the timer's whole life | when the timer fires |
| `🤖 <role> (<type>)` | each subagent of an `invoke_subagent` step | at once | when agy reports a subagent has finished |

Everything comes from the lines agy prints. Untether does not read agy's own transcript or task files.

**When a command counts as background.** agy decides per command how long to wait before letting it run on in the
background, but agy (1.3.3, 1.3.4) doesn't print that value. A command is listed when the model carries on while it is still
running or stops it with `manage_task` (certain), or after it has run for 5 seconds (a guess). So a normal blocking command that takes longer
than 5 seconds is shown as a background row until it ends. This affects the display only. If a future agy prints
the value (`WaitMsBeforeAsync`, `IsDaemon`), Untether uses it instead of the 5 seconds.

**Which subagent finished.** agy tells the parent conversation that a subagent has finished without saying
which one. With several running, Untether marks them finished in the order they were started, so two rows can be
swapped for a moment; the count is right. A subagent that failed is shown as finished (agy doesn't report the
difference). Subagent rows never delay a stall warning.

**Where rows appear.** The [Workspace agent](#the-workspace-agent) has no shell, timer or subagent tool, so in
practice rows appear in Full access.

**Daemon tasks outlive the run.** When agy starts a command as a daemon task (a dev server, say), it sends its
answer straight away and leaves the command running after it exits (agy 1.3.3). Its row disappears when the answer
arrives; the process does not. Untether's end-of-run clean-up stops only the child processes it saw agy start,
which may or may not include a daemon, so don't rely on it either way: check for the process yourself and stop it
when you're done. There is no setting for this yet.

Turn the block off with `[progress] show_background_tasks = false`.

## Known gaps

- **Live sessions are opt-in and partial.** Off by default; when on, only Workspace and Full access chat runs stay
  warm, there is no background hold (agy holds its own result for background work), no turn-only interrupt, and a
  terminal `agy` on the same conversation can fork it (see [Live sessions](#live-sessions)). Approval cards are Ask
  me's ([Ask me](#ask-me)); Plan first has its own Approve / Deny / Let's discuss card (see
  [Plan first](#plan-first)). Approval cards, question buttons and steer need
  [Untether's agy gate](#untethers-agy-gate) on the host.
- **Ask me in a project with agy config Untether doesn't manage** (other hook groups, `.agents/` plugins, MCP
  servers or agents, user-level plugins or MCP servers) needs a chat admin's **Trust current config**
  ([Trusted agy config](#trusted-agy-config)); a foreign `PreToolUse` hook or a custom agent with hooks can't be
  trusted at all.
- **Ask me's previews for `sed_file`, `notebook_edit`, web and MCP tools are generic** (their argument shapes are
  unprobed, P-H13); `sed_file` and `notebook_edit` always ask.
- **Full access has no log-only gate** (the diff rows phase 14 §7 describes); it never claimed gating.
- **Subagents** appear as one action row for the spawn and one status-panel row each; their own steps, output,
  token use and failures aren't shown (agy doesn't put them in the parent's stream).
- **Images.** A Telegram photo reaches agy as a saved file path, not as image input.
- **Long turns can end `CANCELED`** upstream; retry or split the task.
- **Quota and MCP start-up hangs.** A used-up quota on a Google sign-in is stopped by the stderr match above. An
  MCP server that hangs at start-up is left to the ordinary stall warnings and watchdog.
- **Context use is an estimate, and only with a model set.** See [Context use](#context-use-n-ctx). There is no
  row for agy's automatic compaction, but it is counted in the header ([Compaction count](#compaction-count)).
  `/compact` is confirmed in its final.
- **`/export` is lost on restart** and has no terminal turns (see [`/export`](#export)).
- **The quota line under an answer is only as fresh as your last `/usage`** (at most 15 minutes).

## Native vs custom register

The record required by `.claude/rules/runner-development.md` → "Native-first". Checked 2026-10-11 against agy 1.3.3
(`--help`, `agy changelog`, the docs at antigravity.google, and live probes in a scratch repo under `$HOME`); later
rows give their own version and date (latest: agy 1.6.4, 2026-12-24).

| Untether feature | Native route used | What was checked and ruled out |
|---|---|---|
| Workspace = edits in the project | `--mode=accept-edits` | No flag: writes outside temp folders are refused. `--sandbox`: shell is still soft-denied |
| Workspace has no shell tool ([#1037](https://github.com/littlebearapps/untether/issues/1037)) | A custom agent's `tools:` list, chosen with `--agent`; its body is the system prompt | No per-run system prompt (no flag, env var or stream-json field). `permissions.allow` rules are global settings only, prefix-matched, and chained commands still match, so they are not a safe read-only list. An agent's `commandExecutionPolicy: sandbox` doesn't stop the soft-denial. `--add-dir` pointing at a folder with the agent moves agy's workspace there. A workspace `.agents/agents/` file works but writes into the user's repo (rejected, D20) |
| The agent file on disk | — (custom: Untether writes one file under `~/.gemini/config/agents/`) | agy has no way to pass an agent definition per run; a plugin is the other documented place and arrives with the approval gate |
| Telling the user to send `/new` after switching between Workspace / Plan first and Ask me / Full access | — (custom wording only, no state; R3-3 extended it to Ask me) | agy ignores `--agent` on a resume and `init` doesn't say which agent a resumed conversation uses (`init.agent` echoes the flag; `init.tools` lists every tool). Re-checked 2026-10-13, agy 1.3.3, [#1060](https://github.com/littlebearapps/untether/issues/1060). [#1108](https://github.com/littlebearapps/untether/issues/1108): the Workspace agent's own advice leads with `/new` (enough on its own when the chat is already on Ask me or Full access), as a quoted reply in a fixed order with the Full access switch marked "Only if" a chat is still on Workspace or Plan first (rc8 found the model reordering the looser wording), since the agent file is shared and the model can't see the chat's mode; hook payloads (`PreInvocation`, `PreToolUse`) don't name the agent either. Checked 2026-10-15, agy 1.3.5 |
| A background task agy stopped itself reads as stopped | `tool_info.error` on the step's DONE ("context canceled") and `manage_task`'s `Action: kill` / `TaskId: <cid>/task-<step>`; the kill is also proof the command was in the background, so a kill sooner than the 5 s guess below still lists it | — (native). agy sends the kill's step DONE and the kill together, and a `system_message` notice right after (1.3.4; on 1.3.3 it came after the next tool). Checked 2026-10-13, agy 1.3.3 and 1.3.4, [#1062](https://github.com/littlebearapps/untether/issues/1062) |
| A shell command that exited non-zero reads ✗ ([#1527](https://github.com/littlebearapps/untether/issues/1527)) | Partly native: the exit code agy writes at the start of `run_command`'s `tool_info.output` (`Command exited with code N.`) | **Partial**: agy ends the step `DONE` with no `tool_info.error` and the run `SUCCESS`, and has no exit-code field, so Untether matches the anchored text on `run_command` only; a non-zero code makes the row ✗ (output preview kept, `exit_code` in the detail) and its background task failed. Probed 2026-12-09, agy 1.5.27, `sh -c "echo out; exit 4"` in stream-json. Retire if a step carries an exit code or an error for a failed command |
| Telling a cron or webhook run's model it is unattended ([#1055](https://github.com/littlebearapps/untether/issues/1055)) | — (**custom**: one line Untether puts before the prompt of an unattended Workspace run (and, #980, of a cron or webhook whose own `permission_mode` is `ask`: nobody can approve, so everything off the safe list is refused), `utils/antigravity_agent.scheduled_run_note`) | agy has no per-run system prompt (no flag, env var or stream-json field) and one agent file serves every run, so the model can't tell a cron from a chat; with both routes in the agent file it gave the chat's in 2 of 2 live cron fires (rc4 QA). Not in the preamble, which `[preamble] enabled = false` turns off. Checked 2026-10-13, agy 1.3.4. Retire when agy takes a per-run system prompt |
| agy 1.3.4 (self-updated 2026-10-13) | — (no change needed) | `agy changelog` and `--help` re-read; the CLI drift suite is green and `PROBED_CLI_VERSION` is 1.3.4. Relevant changes: an unknown `--agent` name now ends a headless run (rc 1, `ERROR` result naming the available agents) instead of quietly running the default agent, so a missing Workspace agent fails closed (pinned by the drift suite); `--model` with a base model id and no `--effort` now runs at that model's default level, and `/effort --model=<base id>` answers with its levels instead of the 1.3.3 "requires --effort" refusal (Untether still reads either); model-request retries now wait at most 30 s. Stream events, flags and `manage_task` shapes unchanged. Checked 2026-10-13 |
| agy 1.3.5 (self-updated 2026-10-14, [#1091](https://github.com/littlebearapps/untether/issues/1091)) | — (no change needed) | `agy changelog` and `--help` re-read; the CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.3.5, so a 1.3.5 run no longer logs `antigravity.version.newer_than_probed`. Stream events, the `/effort`, `/usage` and `/model` payloads and the unknown-flag signature are unchanged. New: Auto mode and `/compact` (rows below). `agy models` lists every model only with its level as a suffix (`gemini-3.8-flash-medium`); the base id still works for `--model` and for `/effort --model=<id>`, which answers with `available` and the default `current` (high for `gemini-3.8-flash`, medium for `claude-sonnet-5-5`), so `/model set` and the Effort page work unchanged; `gpt-oss-120b`, with or without its suffix, answers `adjustable: false`. A subagent's `system_message` step still carries no sender (row "Which subagent a completion belongs to"). Checked 2026-10-15 |
| agy 1.3.6 (self-updated 2026-10-16, [#1156](https://github.com/littlebearapps/untether/issues/1156)) | — (no change needed) | `agy changelog` and `--help` re-read; `--help` lists the same flags and `--mode` values as 1.3.5, the CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.3.6. Reviewed against the runner: **(1) model stalls.** A model request that gets no data for 5 minutes is now cancelled and retried by agy itself, with no empty response step left behind. agy prints nothing meanwhile, so Untether's ordinary 5-minute stall warning (`progress_edits.stall_detected`) can still appear once at about the moment agy retries, and clears when the retried call streams. Nothing stops the run first: auto-cancel needs 10 warnings, the 10-minute liveness check comes later, and `stall_auto_kill` needs zero TCP connections. Untether's thresholds are unchanged, so a request agy never retries is still caught. **(2) subagent questions.** They were lost on 1.3.5 (the subagent waited forever); headless runs now skip them so the subagent carries on. The gate answers a known subagent's `ask_question` in its `PreToolUse` hook, before agy runs the tool, as it does for the main agent's question, which headless agy has always skipped, so the Telegram card should be unaffected; unprobed on 1.3.6 (AG-58b). **(3) editors.** agy sets `GIT_EDITOR`, `HGEDITOR` and `JJ_EDITOR` to `false` for the agent's commands (native; Untether sets none of them), so `git commit` without `-m` fails at once instead of holding stall warnings back for up to 31 minutes as possible background work. Also new, nothing to change: Claude Opus 5.5 and Sonnet 5.5 for ADC sign-in (both already in the `~N% ctx` table), Auto mode's review changes (no Untether mode passes `--mode auto`), and a fix for an unquoted `description:` containing a colon (the Workspace agent's has none). Checked 2026-10-16 |
| agy 1.4.0 (self-updated 2026-10-16, [#1160](https://github.com/littlebearapps/untether/issues/1160)) | — (no change needed) | `agy changelog` and `--help` re-read; `--help` lists the same flags, subcommands and `--mode` values as 1.3.6, the CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.4.0. A real Workspace turn's `init` lists the same 60 tools and every line still decodes; `-p /hooks` still lists the gate the way the precheck expects, and `agy mcp list` still answers `No MCP servers configured.`. Reviewed against the runner: **(1) terminal status (OSC 7501).** Interactive terminals only: agy checks for support first, and a headless run on pipes printed no escape byte on stdout or stderr, so the stream is unchanged (agy text is also redacted of OSC sequences before it is shown). Untether doesn't pass `AGY_CLI_OSC7501`. **(2) `agy plugin validate`** now applies the loader's own rules, warns about unknown `plugin.json` fields and misplaced files, and adds `--strict` and `--json`. The staged gate passes with no finding, `--strict` included; the drift suite now pins it, since `untether agy-gate install` refuses to install a plugin validate rejects. **(3) launch eligibility check** now retries a briefly unavailable or rate-limited service instead of refusing every message until a restart. Untether starts one agy per run, so the old lock never outlived a run; a retried check can only make a run start later, well inside the stall thresholds. **(4) background commands.** A background command that finishes while the agent keeps working no longer rolls back the agent's file changes, tasks or session cost, and its final output always reaches agy's task log. Untether reads only the stream (never agy's task files), and its token totals come from agy's own `result.usage`, so they can only get more accurate. **(5) directory links** in answers now show the directory name (`pipelines/`) instead of disappearing: plain answer text, rendered as before. Also new, nothing to change: the `alt+m` shortcut and the `/diff` Commit Tree fixes (interactive only) and plugin MCP servers' `${VAR}` request headers (the gate has no MCP server). Not probed live: the hook payloads, which the changelog doesn't mention; the rc9 live run on 1.4.0 passed AG-58b, AG-34c, U1 and `/usage`. Checked 2026-10-16 |
| agy 1.4.10 (self-updated 2026-10-30 from 1.4.3, [#1209](https://github.com/littlebearapps/untether/issues/1209)) | — (no change needed) | `agy changelog` (1.4.4 to 1.4.10) and `--help` re-read; the CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.4.10. Flags, `--mode` values, the `/effort`, `/usage` and `/model` payloads and the unknown-flag signature are unchanged. Relevant changes: hook commands get `lastUserInput` on stdin (1.4.7; the gate reads payloads with plain `json.loads`, so an extra field is ignored); failed, cancelled and interrupted tool calls reach the model as errors, not ordinary results (1.4.8); headless `-p` runs skip the transcript render and status-line commands (1.4.7); `plugin validate` adds a `note` when `plugin.json` has no logo (1.4.9; the gate is never published, so the drift suite allows notes and still fails on warnings and errors). Checked 2026-10-30 |
| agy 1.5.10 (updated 2026-11-18 from 1.4.11, [#1254](https://github.com/littlebearapps/untether/issues/1254)) | — (no change needed) | `agy changelog` and `--help` re-read; the CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.5.10; AG-1 and AG-12e pass live. Relevant changes: rate-limit waits of up to 4 min are retried instead of ending the turn, while spend-cap and quota errors stop it at once; sandboxed commands can no longer read `~/.config`; a silent long-thinking response waits 10 min before counting as stalled; answers now carry `file://` links ([#1250](https://github.com/littlebearapps/untether/issues/1250)). Checked 2026-11-18 |
| agy 1.5.12 (self-updated 2026-11-19, [#1272](https://github.com/littlebearapps/untether/issues/1272)) | agy's own tool names and argument names | The file tools are now `read_file` (`Path`, `StartLine`, `EndLine`, `ByteOffset`), `write_file` (`Path`, `Content`, `Overwrite`, and `Append`, on the Ask me safe list since [#1722](https://github.com/littlebearapps/untether/issues/1722)) and `edit_file` (`Path`, `Target`, `Replacement`, `AllowMultiple`, or a list of those under `Edits`), in `step_update` and in hook payloads (seen live on 1.5.12, and in the dev journal on 1.5.10; the argument names come from the 1.5.12 binary's schemas). `agy changelog` doesn't mention it and no zero-token probe shows it. Untether accepts both name sets: the Ask me safe list, the Plan first capture, progress rows and held-step mapping. The Workspace agent file keeps the 1.3.x names: agy 1.5.x maps them (Workspace runs call `read_file` under it). The CLI drift suite, gated tier included, is green and `PROBED_CLI_VERSION` is 1.5.12. Checked 2026-11-19 |
| agy 1.5.13 Workspace agent's list and search tools ([#1368](https://github.com/littlebearapps/untether/issues/1368)) | — (**gap**: agy 1.5.x has no list or search tool) | Probed 2026-11-22 on 1.5.13 with project-level test agents: `list_dir`, `find_by_name` and `grep_search` in a custom agent's `tools:` give the model nothing; `view_file` / `write_to_file` / `replace_file_content` / `multi_replace_file_content` become `read_file` / `write_file` / `edit_file`; the 1.5 names work directly, but naming both sets ends the run (`tool name conflict: multiple tools resolved with name "read_file"`). agy's own default agent shows the model no list or search tool either (it lists through `run_command`), and `init.tools` still prints the 1.3 names. So the agent file keeps the 1.3.x names (valid on every supported agy, 1.3.1 up) and its prompt names the 1.5 tools and says plainly that Workspace can't list or search; a listing needs Full access or Ask me (a shell command). Re-check when agy adds a list or search tool |
| agy's Auto mode (`--mode auto`, 1.3.5, [#1091](https://github.com/littlebearapps/untether/issues/1091)) | — (no Untether mode uses it) | agy's changelog: Auto "approves file edits and safe commands without asking and still prompts before irreversible actions", and a separate agent reviews commands that would leave the terminal sandbox. **Workspace** can't map onto it: Workspace promises no shell, and Auto runs commands it judges safe. **Full access** can't either: Auto is narrower, and Full access is the user's explicit choice of everything. **Ask me** is the only candidate (approval cards for the risky calls only), but print mode can't prompt, so whatever Auto would ask about is denied (agy's stderr says to add an allow rule or use the bypass flag), and a hook `allow` can't grant a tool without the bypass flag (E1; unprobed under Auto), while Ask me's bypass runs pass no `--mode`. On lba-1's account (Google AI Pro) agy prints `warning: --mode auto is not available for this account; continuing in the default mode.` and runs in its **default** mode (stricter than Workspace: a probe's `echo` was denied, `denied_actions: command`), and `init.permission_mode` still says `request-review`, so the stream can't tell Auto from the fallback; only stderr can. `--mode` takes one value, so Auto can't combine with plan. `check_mode` refuses `auto`, and the drift suite fails when agy offers a `--mode` value nobody has reviewed. Unprobed: Auto on an account that has it, and agy's `agentMode` setting (`-p /config`, empty on lba-1) set to `auto` under Full access or Ask me, which pass no `--mode`. Checked 2026-10-15, agy 1.3.5 |
| `/compact` (agy 1.3.5, [#1091](https://github.com/littlebearapps/untether/issues/1091), closed by [#1114](https://github.com/littlebearapps/untether/issues/1114)) | agy's own `/compact`: a `/compact` (or `/compact <message>`) prompt goes to the chat's conversation as the stream-json line itself, in a run without `--disable-slash-commands`; agy's `checkpoint` step plus its empty `SUCCESS` result is the confirmation (see [`/compact`](#compact)) | Usable headless: `agy -p /compact --conversation=<id>` and a stream-json `/compact` line both compact — a `checkpoint` step, then a `SUCCESS` result with an empty `response` and no new tokens; `-p` also prints `warning: run ended with no output and no recorded error`. Re-probed for #1114 with Untether's own Workspace argv (`--input-format stream-json --output-format stream-json --print-timeout 0 --conversation=<id> --mode=accept-edits --agent=untether-workspace`, no `--disable-slash-commands`): `user_input`, `system_message`, `checkpoint` (DONE, about 6 s), then `SUCCESS` with `response: ""`, rc 0, nothing on stderr (fixture `compact`). Neither route says how many steps were summarised or how much smaller the context got (TUI only), so the final has no token figure. Still custom: the no-conversation reply (agy would start a fresh conversation and compact nothing) and never steering it (the gate injects text). Not probed: `/compact` under `--mode=plan` and under the bypass flag (Ask me, Full access); compaction runs no tools, so neither mode should matter. Checked 2026-10-15, agy 1.3.5. Headless only up to 1.5.18: from 1.5.25 see the next row |
| `/compact` on agy 1.5.25 and later ([#1472](https://github.com/littlebearapps/untether/issues/1472)) | agy's own print-mode command list, `agy -p /help` (zero tokens, `command_result` `{"commands": [{"name", "aliases"}]}`), read once per agy binary; `/compact` is sent only when it lists `compact`, or to agy 1.5.18 and older | — (**gap**: no headless compaction). On 1.5.25 a stream-json `/compact` line and `agy -p "/compact" --conversation=<id>` both reach the model (`user_input`, `system_message`, `agent_response`; no `checkpoint`), so it is not available headless. `--help` has no compaction flag; `agy conversations compact` only shrinks idle saved conversation files on disk (1.5.20), not the context; `AGY_CLI_AUTO_COMPACT_OVERRIDE` only moves agy's automatic threshold; `/context` is refused in print mode. `-p /help` ("Commands available in print mode") lists agents, changelog, config/settings, credits, effort, help, hooks, model, permissions, plugin, skills, usage/quota, and no compact. The changelog (1.5.19 to 1.5.25) names no change to `/compact`. Custom: the plain refusal, and the version floor (unverified whether `/help` ever listed `compact` on the agy versions that did compact, so it can't be the only test). Retire both when a headless `/compact` returns. Checked 2026-12-06, agy 1.5.25. **Re-checked 2026-12-21, agy 1.6.1** ([#1690](https://github.com/littlebearapps/untether/issues/1690)): unchanged. `-p /help` lists the same commands (no compact); `agy -p /compact --conversation=<id> --output-format stream-json` gives `user_input`, `system_message`, `agent_response` ("`/compact` was received as a regular message…"), no `checkpoint`; `--help` still has no compaction flag; the changelog to 1.6.1 names no `/compact` change. The interactive TUI still has it (`/compact  Compact the conversation now`; run on a resumed conversation it printed `Conversation compacted · 7 steps summarized`), which is the user's native route (TUI-only, so not usable by Untether). `agy acp` handles `/compact` as a slash command (changelog 1.5.15); ACP is the v0.36.4 work ([#1481](https://github.com/littlebearapps/untether/issues/1481)) and the place to look for a headless route. `AGY_CLI_AUTO_COMPACT_OVERRIDE` reaches agy only when added to `[security] env_extra_allow` (the env filter drops it otherwise) |
| Warm (live) sessions ([#977](https://github.com/littlebearapps/untether/issues/977)) | `--input-format stream-json` with stdin left open, already Untether's input format (`--help`: "reads one NDJSON message per line from stdin and runs a turn for each") | — (**built**, 0.36.2rc6: `[antigravity] live_sessions`, default off; Workspace and Full access chat runs only; see [Live sessions](#live-sessions). Dev-bot rows AG-62 to AG-69 passed 2026-11-27 on agy 1.5.18). Probed 2026-11-26 on agy 1.5.17 (model `gemini-3.8-flash-low`, `--mode=accept-edits`): one process answers each `{"event":"user"}` line with one `result`, same pid and `conversation_id` in `init` and every `result`; `step_index` keeps counting across turns; `num_turns` and `usage` are conversation totals and keep growing in one process (turn 2 read 8 919 cache tokens), and `duration_seconds` is wall time since spawn, idle included. Each turn ends with its one `result`; the next starts with a `user_input` `DONE` step, with no other ready or idle signal. **Mid-turn lines (G14)**: a line written while a turn runs is neither rejected nor merged; agy queues it and runs it as its own turn straight after the current `result`, with `queuedMessages` at its default `queue` and with `--settings={"queuedMessages":"send-immediately"}` alike, in a thinking turn and in a multi-tool turn, so stdin is queue-only. Closing stdin while idle ends the process with rc 0 within a second, stderr empty. SIGINT mid-turn gives a `result` `ERROR` with `finished_reason: interrupted` and then ends the whole process (rc 1): there is no turn-only interrupt, and stdin control messages exit rc 2 (row below). Cost: spawn to `init` 1.66–1.90 s over four runs; idle RSS 261–271 MB after one turn, 282–290 MB after four (one process, no children). A `/compact` line works too if `--disable-slash-commands` is left off. agy 1.5.18 (self-updated 2026-11-27): `--help` text for `--input-format` unchanged and its changelog has no stream-json entry; the turn probes were not re-run. Checked 2026-11-27, agy 1.5.17 (probes) and 1.5.18 (`--help`, changelog) |
| Footer tokens for one run | `step_update.usage` on the run's `agent_response` steps, summed | `result.usage` is the conversation's running total; its difference also counts a cancelled run that never reported a result. The sum matched the difference exactly on every capture. Checked 2026-10-13, agy 1.3.3, [#1062](https://github.com/littlebearapps/untether/issues/1062) |
| Showing an answer held for background work | Partly native: with the gate, the `Stop` hook's `fullyIdle: false` says the model has finished its turn and agy is waiting (the `⏳ background` note says so); the text itself is a **gap** | Nothing is printed during the hold; a SIGTERM during it gives `result.response: ""` though the model call ran; `Stop` carries no text (and a timer can still start another model call, probe pb2). The text is only in `transcript_full.jsonl` (rule 3, not read). Checked 2026-10-13, agy 1.3.3/1.3.4, [#1061](https://github.com/littlebearapps/untether/issues/1061) |
| Questions in Telegram ([#980](https://github.com/littlebearapps/untether/issues/980)) | agy's own `ask_question` tool, answered through a `PreToolUse` hook (`deny` + a reason that carries the answer, E3); the hook is installed with `agy plugin install` | Partly **custom**: headless agy skips `ask_question` and has no answer channel but a hook. The hook command, socket and plugin files are Untether's. Checked 2026-10-13, agy 1.3.3/1.3.4 |
| Steer into a running turn ([#981](https://github.com/littlebearapps/untether/issues/981)) | `PreInvocation` hook `injectSteps[].userMessage` | Partly **custom** (the queue and the socket). agy's "Queued Messages" setting is the `settings.json` key `queuedMessages` (`queue`, the default shown by `-p /config`, or `send-immediately`), and `--settings` (in `--help` from 1.5.16 at the latest) ("settings for this session only, never saved") can set it per process. It doesn't reach stdin: with either value a stream-json line written mid-turn waits for the turn's `result` and runs as its own turn (probes P3–P5, agy 1.5.17, see the warm-sessions row), so stdin can queue but can't steer. Stdin `control_request` is refused (rc 2). Checked 2026-11-27, agy 1.5.17 (probes) and 1.5.18 (`--help`) |
| Holding queued messages after a config change ([#1803](https://github.com/littlebearapps/untether/issues/1803)) | — (**custom**, `antigravity/config_hold.py`) | agy loads hooks, plugins and agents when it starts and has nothing headless that reviews a change first: `--help` has no flag for it, the 1.6.x hook review is in the interactive `/plugin` screen and covers plugins only, and the changelog mentions workspace trust for interactive starts only (`-i`). The queue is Untether's too, so agy can't hold it. Checked 2026-12-26, agy 1.6.4 (`--help`, `agy changelog`) |
| `agy acp` (Agent Client Protocol stdio server) | `agy acp`, listed in `--help` since 1.5.0 with no Experimental label | — (**not used yet**; tracked as an ACP transport for v0.36.4 in [#1481](https://github.com/littlebearapps/untether/issues/1481), not part of #977). Zero-token handshake (`initialize`, `session/new`, then stdin EOF, rc 0), last run 2026-11-27 on agy 1.5.18: `agentInfo.version` 1.5.18; `loadSession`; `sessionCapabilities` `resume`, `close`, `load`, `list`, `additionalDirectories`; modes `default`, `accept-edits`, `plan`; config options `model`, `thought_level`, `mode`; auth methods `oauth-personal`, `oauth-business`, `gemini-api-key`, `agent-platform`; `session/update` notifications. The changelog adds native cancel, steer by a second prompt, permission requests, question forms and context updates (1.5.0–1.5.16), and since then: MCP tool and file-read output in tool call updates (1.5.19); `session/list` hides other apps' conversations and `session/load` / `session/resume` refuse them with `-32002` (1.5.20); one permission diff per edit hunk (1.5.22); standard `session/fork` (`sessionCapabilities.fork`) and `-32002` instead of `-32602` for an unknown `sessionId` (1.5.23); `autoReview` metadata (`agentCapabilities._meta.antigravity.autoReview`, on `tool_call` and `session/request_permission` in `auto` and `accept-edits`) telling auto-approved calls from escalated ones (1.5.25). `agy acp --help` on 1.5.25 lists `--stdio` (the default transport), `--process-per-session`, `--login` (ACP terminal auth), `--dangerously-skip-permissions`, `--sandbox`, `--agent` and `--add-dir`. None of this was probed beyond the 1.5.18 handshake. It is a different protocol from stream-json: adopting it means a new client, translation, approval and question mapping and a re-review of Ask me, so the stream-json warm session stays #977's route. Google's revised terms name ACP wrapping as a permitted interface (see the note at the top). Checked 2026-12-06, agy 1.5.25 (`--help`, `agy acp --help`, `agy changelog`; no handshake) |
| Ask me approvals ([#980](https://github.com/littlebearapps/untether/issues/980)) | `--dangerously-skip-permissions` plus a `PreToolUse` hook answering `allow` / `deny` (`deny` reason shown to the model and not retried, E2); agy's default agent | Partly **custom**: the safe list, path rules, approval card, "always allow" grants and unattended policy are Untether's. agy has no headless approval prompt, and a hook `allow` can't grant a tool in agy's default mode (E1), so the gate needs the bypass flag; `ask` / `force_ask` are auto-approved under bypass, so they are never returned (D22.3). `permissionOverrides` is unprobed for persistence (P-H11) and never emitted. Checked 2026-10-13, agy 1.3.4 (live: approve, deny, timeout, always-allow, unattended deny, a subagent's call) |
| User-level MCP servers in scope for Ask me | `agy mcp list` ("No MCP servers configured.") | The planted-config scan only stats `~/.gemini/config/mcp_config.json` (D33); an existing file says nothing about servers (lba-1 has an empty one). `-p /mcp` is refused in print mode, and `agy mcp list` doesn't list a project's `.agents/mcp_config.json` (that stays with the scan). Checked 2026-10-13, agy 1.3.4 |
| A hook that fails blocks the tool (security review 3 M3, [#1476](https://github.com/littlebearapps/untether/issues/1476)) | — (**custom** from agy 1.5.25). agy 1.3.4 to 1.5.24 blocked the tool for a `PreToolUse` hook that exited non-zero, was killed or printed non-JSON (probed 2026-10-13, `probes/1.3.4/`). agy 1.5.25 (2026-12-05) made user and workspace `PreToolUse` hooks **fail open** on a non-zero exit, a missing binary, a timeout, invalid JSON or an unknown decision | Checked agy 1.5.25, 2026-12-06 (`agy changelog`, `--help`, the hooks reference bundled in the binary: "Error Handling"). Only "exit 0 + `{"decision": "deny"}`" blocks now. The one native fail-closed route is an organisation-required hook (`/etc/antigravity/admin_settings.json`, an enterprise admin setting): not available with the user's own login and needs root, so it fails "works on Untether's surface". `hooks.json` handlers take only `type`, `command` and `timeout`: no per-hook fail-closed option. Custom: plugin version 3's `PreToolUse` command keeps the Python hook's output and prints it only when the hook exited 0, else a deny (exit 0); the interpreter guard stays. agy's own hook timeout can still kill the shell (no decision, tool runs), so the hook's own wait (deadline + 30 s, plus at most 4 s connect and send) ends at least 20 s before `wait + 60` (pinned by `test_hook_gives_up_well_before_agys_hook_timeout`). Retire if agy adds a per-hook fail-closed option for user hooks |
| agy 1.5.25 (self-updated 2026-12-05, [#1476](https://github.com/littlebearapps/untether/issues/1476)) | — (gate hook command changed, plugin version 3) | `PreToolUse` hooks fail open on execution errors (row above). Every earlier install reads as "not current": Ask me refuses until `untether agy-gate install` is run again. Checked 2026-12-06 |
| agy 1.6.1 subagents can't ask questions ([#1698](https://github.com/littlebearapps/untether/issues/1698)) | — (agy's change; nothing to intercept) | A subagent's tools were `read_file, write_file, edit_file, run_command, manage_task, search_web, schedule, define_subagent, invoke_subagent, manage_subagents, send_message, run_workflow, swarm`, with no `ask_question` (two live runs on 1.6.1, 2026-12-21; the list is the child's own report). It had the tool on 1.5.x (AG-58b passed). The gate still answers a subagent's question if a later agy brings it back. The full review of 1.5.19 to 1.6.2 is the next row |
| agy 1.5.19 to 1.6.2 ([#1742](https://github.com/littlebearapps/untether/issues/1742)) | — (no change needed) | `agy changelog` read for every release in the range; the CLI drift suite, gated tier included, is green on 1.6.2 and `PROBED_CLI_VERSION` is 1.6.2. The breaking entries already had their own fixes: unknown `--conversation` ids error (1.5.20), hooks fail open and headless `/compact` is gone (1.5.25), subagents can't ask (1.6.0). Others that touch Untether: `accept-edits` no longer skips agy's own protection of `.env`, `.git`, `.vscode` and `~/.gemini` (1.5.24), so a Workspace run can refuse more; a hook `deny` now also holds for tools without a static permission (1.5.27); a hook that exits 0 without a `decision` means "allow, with agy's normal checks" (1.5.30), and Untether's hook always prints one when it decides. The Workspace agent on 1.6.2 named `read_file`, `write_file`, `edit_file`, `ask_question` and `manage_task` as its tools (its own report), so there is still no list or search tool. Checked 2026-12-23 |
| agy 1.6.3 and 1.6.4 ([#1769](https://github.com/littlebearapps/untether/issues/1769)) | — (no change needed) | `agy changelog` read for both; the CLI drift suite, gated tier included, is green on 1.6.4 and `PROBED_CLI_VERSION` is 1.6.4. `--dangerously-skip-permissions` can no longer win a startup race against a Gemini Enterprise admin's controls (1.6.3): only a host with such a policy sees a difference, and there Full access and Ask me may now be refused more, never less. 1.6.4 also shows an `ask_question` that a `PreToolUse` hook allowed (it used to hang); Untether's gate answers that tool itself, so nothing changes. `run_command` now always accepts `NotificationTimeoutSeconds`; a plain command on 1.6.4 didn't send it, and an Ask me card that has it shows it as an extra argument. Subagents nest 5 deep instead of 10, and headless runs can be hidden from `/resume` in agy's terminal (`showHeadlessSessions`, shown by default); `--conversation <id>` still opens them. Not tried: a host with an admin policy. Checked 2026-12-24 |
| Not carrying out a cancelled prompt ([#1841](https://github.com/littlebearapps/untether/issues/1841)) | — (**custom**: a note before the next prompt) | Nothing native drops or rewinds a prompt headlessly. `/rewind` is refused in print mode (`is not available in print mode`) and exists only in the terminal UI; `agy conversations` has `list`, `clean` and `compact`; a stdin `control_request` ends the session; SIGINT and SIGTERM leave the same history. Probed on 1.6.4: stopped 0.3 s after `user_input`, the next prompt ("What colour is grass?") ran the cancelled command 4 of 4 times (one-shot and warm, both signals); with the note 0 of 9. Not repeated when stopped during a command, between two commands or mid-text (1 try each). Checked 2026-12-26. Stopped while a background `sleep` ran, with "when it finishes or stops, create x.txt" ([#1926](https://github.com/littlebearapps/untether/issues/1926)): the next prompt ("Name a bird") created it 4 of 4 times, with the note 0 of 3; "repeat your last answer" and asking for the file again still worked. Checked 2026-12-29. Retire when agy can drop an unanswered prompt headlessly |
| Moving a resumed conversation to another folder ([#1864](https://github.com/littlebearapps/untether/issues/1864)) | — (**custom**: one saved conversation per project and branch, and a record of where each started, `antigravity_folders.json`) | Nothing native moves it. Resumed from B with `--conversation=<id>`, a conversation started in A ran `pwd` and wrote in A in every case: the process's own folder, `--add-dir=B`, `--project` (the default and B's own) and `--new-project`, one try each. `--add-dir` and the process folder change only what Workspace's file check allows, for that run. `init` reports the process's folder, so the stream can't reveal it either; a `PreToolUse` payload's `workspacePaths` does, but only in runs with the gate. A line in the prompt ("your working folder is now B") worked in two tries, but it is a request to the model, not a guarantee. Probed on agy 1.6.4, 2026-12-27. Retire when agy can resume a conversation in another folder |
| Removing a plugin folder agy didn't install ([#1751](https://github.com/littlebearapps/untether/issues/1751)) | `agy plugin uninstall untether-gate` | Native, nothing to work round. agy 1.6.4 removes whatever is at `~/.gemini/config/plugins/untether-gate` with rc 0, listed in `import_manifest.json` or not (tried: a hand-made copy, a lost manifest, a missing or broken `plugin.json`, another name in it, an empty folder, a file, a link). It exits 1 with `is not installed` only when nothing is there, and Untether doesn't call it then. Checked 2026-12-26 in a sandbox with its own home. Not tried on 1.6.2 or 1.6.3 |
| Keeping the run's token from the commands agy runs (security review 3 L1) | — (**gap**) | agy 1.3.4 has no flag or setting to drop variables from a tool's environment (`--help`, `--sandbox` only restricts the terminal). Probed 2026-10-13: a `run_command` is a direct child of agy and sees the `UNTETHER_AGY_GATE*` variables, exactly as a hook does. Untether instead checks the connecting process (below agy's pid, the hook's exact command line); the residual is in [Security](../../../how-to/security.md#antigravity-telegram-questions-and-steer) |
| Search arguments as flags (security review 3 M4) | Native: agy 1.3.4 runs `git grep --untracked --no-recurse-submodules --fixed-strings -l -- <Query> <Includes…>` in a git repo and searches itself elsewhere; `find_by_name` searches itself. A `Query` of `--pre=<script>`, an `Includes` of `--pre=…`, a `Pattern` / `Excludes` of `--exec=…` ran nothing | Untether still refuses the safe list to any `grep_search` / `find_by_name` value starting with `-` (another version or backend could read it as a flag). Probed 2026-10-13, agy 1.3.4 (argv-logging `git` / `rg` / `find` shims on `PATH`; the Workspace agent — the default agent offers neither tool to the model in print mode) |
| Installing the gate's hooks | `agy plugin validate` / `install` / `uninstall` (R3-1) | A hand-dropped folder is loaded but not listed by `agy plugin list` and can't be enabled or disabled (P-H0) |
| Background rows for timers and subagents ([#978](https://github.com/littlebearapps/untether/issues/978)) | The stream's own steps: `schedule` (open for the timer's life), `invoke_subagent` (`Subagents[]` / `subagent_info.subagents[]`) | Nothing custom to rule out. `/tasks` and `/agents` are TUI only. Checked 2026-10-12, agy 1.3.3 |
| When a `run_command` counts as background | Partly native: `WaitMsBeforeAsync` / `IsDaemon` if the step's parameters carry them; a later model step while the command is still open (agy runs tool calls one at a time). Otherwise **custom**: 5 s since the step opened | The 1.3.3 and 1.3.4 streams carry only `CommandLine` (the per-call value, 5000 / 10000 / 500 / 0, is in hook payloads only), so headless stream mode fails the "available on Untether's surface" test. A `manage_task` kill naming the task also counts. Checked 2026-10-12, re-checked 2026-10-13 on agy 1.3.4. Retire when the stream prints the value or the approval gate's hook supplies it |
| Which subagent a completion belongs to | Partly native ([#1086](https://github.com/littlebearapps/untether/issues/1086)): a timer with a `TimerCondition` cut short by a message prints `Timer cancelled early: … met by a message from <sender>.` on its `DONE`, which names the child; `manage_subagents` `kill_all` / `kill` ends the rows it stops. Otherwise **custom**: first started, first finished | The parent stream's `system_message` step has no content (no sender, re-checked on 1.3.5) and the stream drops `TimerCondition` from the `schedule` parameters. The child's id is in agy's transcript file (`sender=`), which Untether doesn't read (rule 3: no engine state files). First in, first out is wrong whenever the second child finishes first (seen live on 1.3.5). Checked 2026-10-12, agy 1.3.3; re-checked 2026-10-14, agy 1.3.5. Retire when the stream names the child or the gate's hook reports it |
| `/continue` resumes only this project's conversation ([#1039](https://github.com/littlebearapps/untether/issues/1039)) | — (**custom**: reads one agy file, `~/.gemini/antigravity-cli/cache/last_conversations.json`, for the exact run directory and passes the native `--conversation=<id>`) | `--continue` is native but fails the "meets the feature's real requirement" test: it also resumes a conversation from a parent or child directory (probe P-L5, one run each way), and `--help` lists no flag, setting or env var that limits it to the current directory. Reading an engine state file is the exception recorded in decision D33, limited to this file. An id listed under more than one path is refused, because agy also records the directory a conversation was resumed from. Checked 2026-10-12, agy 1.3.3. Retire when agy scopes `--continue` to the current directory or adds a flag for it |
| Telling a timer's or command's completion notice from a subagent's | — (**custom**: one `system_message` is expected after each finished background command or timer and after each `manage_task` kill, and dropped when the next tool starts) | Same content-less `system_message`. A timer cut short by a message gets no notice of its own: that message is its wakeup, so the one expected is spent on it ([#1086](https://github.com/littlebearapps/untether/issues/1086)). Still a guess when a timer fires on time: agy holds every later line while the `schedule` step is open, so a subagent's result that arrived meanwhile is printed before the timer's own notice and is the one spent (1.3.5). Checked 2026-10-12, agy 1.3.3; re-checked 2026-10-14, agy 1.3.5. Retires with the row above |
| Context window for `~N% ctx` ([#979](https://github.com/littlebearapps/untether/issues/979)) | — (**custom**: a seeded table, `utils/antigravity_context.py`, of the input limits on Google's own model pages; an unknown model gets no percentage) | Fails "available in headless / stream-json mode". `contextWindow` in `-p /config` is a user setting, not a readout: empty with no `--model` and with each of five models tried. No key in 14 run streams names a window, a limit or a maximum. `/context` is refused in print mode ("it opens the interactive context breakdown"). The binary has a status-line payload (`context_window.context_window_size`) and `ContextWindowMetadata.max_context_tokens`; neither reaches print mode. `agy models` and `-p /model` list no window. The `gemini-3.1-pro` row assumes agy's id is the API model `gemini-3.1-pro-preview`. Checked 2026-10-12, agy 1.3.3. Re-checked 2026-12-06 on agy 1.5.25 for the Gemini 4 rows ([#1475](https://github.com/littlebearapps/untether/issues/1475)): `contextWindow` in `-p /config` is still empty, `/context` is still refused in print mode, and `agy models` and `-p /model` still name no window. Re-checked 2026-12-24 on agy 1.6.4 ([#1749](https://github.com/littlebearapps/untether/issues/1749)): the status-line payload reaches a script only in the terminal UI, where `context_window_size` was 1,048,576 for every Gemini and Orchestrator id and 1,000,000 for both Claude ones (read with `agy --settings '{"statusLine":…}' --model <id>`, which saves nothing); the run stream still names no window. **Retire when agy reports a window in the stream** |
| Tokens in context for `~N% ctx` | `step_update.usage` on the latest finished `agent_response` step: `input_tokens` + `cache_read_tokens` | `result.usage` is a running sum over every model call and every earlier turn, so it is not the context size. agy has no context-usage request, so the figure is not corrected for compaction until the next model call. Checked 2026-10-12, agy 1.3.3 (`step_update.usage` was seen on 1.3.1 and 1.3.3) |
| Session compaction count ([#1182](https://github.com/littlebearapps/untether/issues/1182)) | every `DONE` `checkpoint` step (automatic and `/compact`) | Native. Probe 1182-0, agy 1.5.17, 2026-11-26. Counted by the bridge per conversation |
| Which model a run used, for `~N% ctx` | `init.model` only | It is present only when `--model` is passed (it echoes the flag); with no flag nothing in the stream names the model, so no percentage is shown. `-p /model` answers with the default model for 0 tokens but is a second process answering for the account, not for the run, and a hook payload's `modelName` needs the approval gate; neither is used. The id Untether would pass is not used either: it is not proof of what agy ran. Checked 2026-10-12, agy 1.3.3 |
| AI credits on `/usage` ([#979](https://github.com/littlebearapps/untether/issues/979)) | `agy -p /credits` (0 tokens; `remaining_credits`, `upgrade_uri`) | Nothing custom. Checked 2026-10-12, agy 1.3.3. Not checked on an API-key sign-in |
| Quota line under an answer | The cached answer of `agy -p /usage` | Partly custom: agy has no push or cheap in-stream quota value (`/usage` is refused inside a stream-json session), and a probe before each final would delay it, so the line only reads what `/usage` cached (15 min at most). Checked 2026-10-12, agy 1.3.3. Revisit if the stream starts carrying quota |
| Plan first ([#981](https://github.com/littlebearapps/untether/issues/981)) | `--mode=plan` under the no-shell agent; approve = `--conversation=<id> --mode=accept-edits`; revise = `--conversation=<id> --mode=plan` | Partly **custom**: agy has no headless "plan ready" signal (`result` and `init.permission_mode` are the same as any turn's) and no way to answer a plan from print mode, so Untether detects the plan from the finished `write_to_file` into `brain/<conversation id>/`, reads that one file and its sidecar (realpath-contained; the D33 exception extended to this file), and keeps the pending-card store itself. agy 1.3.2's `artifactReviewPolicy` is a settings key (changing it would edit the user's agy settings). Checked 2026-10-12/13, agy 1.3.3. Retire when the stream carries the plan or agy can wait for a review headless |
| `/export` | — (**custom**: Untether's in-memory record of the events it saw) | agy writes `transcript_full.jsonl` under `brain/<id>/` but has no export command or flag for it, and reading it is rule 3 (an engine state file, holding whole file contents). Not read. Checked 2026-10-12, agy 1.3.3 |
| A trigger's wall-clock limit (`max_elapsed_s`, [#1125](https://github.com/littlebearapps/untether/issues/1125)) | `--print-timeout=<n>s` | **Partial**: on expiry agy reports `SUCCESS` with a partial answer and prints `[agy] print timeout after …` on stderr (REVIEW m2). Untether turns that result into a time-limit error when it has seen the stderr line by then, and keeps its own timer 30 s later as a backstop. Not live-tested; checked against `agy --help` on 1.5.14, 2026-11-23 |
| "Trust current config" for Ask me ([#1032](https://github.com/littlebearapps/untether/issues/1032)) | — (**custom**: a fingerprint of the foreign set and a per-chat record, `antigravity/gate_trust.py`, `antigravity_trust.json`) | Checked agy 1.5.17/1.5.18, 2026-11-26 (`--help`, `agy changelog`, bundled `agy-customizations` docs, probe 1032-0). No native way to pin loaded config: no flag, setting or subcommand lists a digest of loaded customisations or refuses to start when they change, and `--settings` can't remove hooks from other files. agy's own "workspace trust" is a TUI prompt deciding whether a folder's config loads at all, not whether Untether may bypass beside it; headless `-p` loads workspace hooks regardless, and Untether never writes agy's trust store. P-T1: `-p /hooks` never lists hooks in a custom agent's front matter (a scalar or mapping `hooks` drops the agent silently; a string list loads but isn't listed), so agents with hooks are untrustable. P-T2: the digests are stable across consecutive listings. Fail-closed choices beyond the plan (2026-11-26): a revoke is kept in memory even when the file can't be saved; a failed or timed-out post-run re-check revokes too; any `hooks` key in any `.md` in the agy set rules trust out (`hooks: []` included). Codex adversarial reviews (2026-11-26): finding 1 (a trusted hook runs a project file the agent edited, e.g. `package.json` or `scripts/check.js` behind `npm run check`) is closed by making every in-project edit ask in a trusted run (a protected-file list was tried first and couldn't cover imported modules, tests or tool configs); finding 2 (T3: config swapped between the checks and agy loading it) is an accepted residual. Retire if agy ships a native pin or lists agent hooks |
| agy 1.5.17 / 1.5.18 (self-updated 2026-11-24 … 26) | — (no change needed) | `agy changelog` and `--help` re-read for #1032: 1.5.17 (MCP OAuth refresh, sensitive-file protections for enterprise gateways) and 1.5.18 (image validation, Windows plugin drives, `file:///` permission paths) change nothing the runner or the gate relies on |

Retire or revisit when agy can continue a turn after a soft-denial, takes a per-run system prompt or tool list, or
lets `--agent` change on a resume.

## Configuration

```toml
[antigravity]
model = "gemini-4-hydrogen"    # optional; passed as --model=<id>
cmd = "~/.local/bin/agy"       # optional; default: agy on PATH, then ~/.local/bin/agy
permission_mode = "workspace"  # workspace (default) | ask | plan | full
approval_timeout_s = 900       # optional; Ask me's approval wait, 60-3000 s, never longer than the plugin's
live_sessions = false          # optional; true keeps agy warm between messages (Workspace / Full access chats, #977)
```

See the [config reference](../../config.md#antigravity). Unknown keys are ignored.

## Log events

`antigravity.session.started` (`agy_version`, `resumed`), `antigravity.run.timing`, `antigravity.denied_actions`,
`antigravity.auth.required` / `.killed`, `antigravity.account.blocked`, `antigravity.quota.exhausted`,
`antigravity.credits.low`, `antigravity.conversation.missing`, `antigravity.permission_mode.mismatch`,
`antigravity.workspace_config_present` / `_changed` / `.unattended_refused`, `scheduler.jobs_held` (`count`; queued
messages waiting after a change), `held_jobs.run_anyway` (`started`), `antigravity.config_check.fetched` /
`.failed`, `antigravity.effort.dropped`, `antigravity.tos_notice.shown`, `antigravity.version.unsupported`,
`antigravity.argv.invalid_value`, `antigravity.continue.resolved` / `.refused` (`reason`) / `.lookup_failed`,
`antigravity.workspace_agent.installed` / `.unavailable`, `antigravity.plan.detected` / `.card` / `.no_artifact` /
`.superseded` / `.sidecar_missing` / `.unreadable` / `.decision` (`decision`, `path=resume`) / `.tap_refused` /
`.cwd_changed`,
`antigravity.gate.listening` (`token_len`) / `.closed` / `.precheck` / `.precheck_failed` (`reason`) / `.request`
(`hook_event`, `tool`, `step`, `child`, `foreign`) / `.decision` (`decision`, `kind`, `tool`, `source` =
`policy` / `user` / `always` / `timeout` / `unattended` / `internal` / `rate`) / `.card` (`request_id`, `tool`, `why`)
/ `.always_granted` (`command_sha`) / `.withdrawn` / `.user_mcp` / `.ambiguous_args` / `.policy_failed` /
`.bypass_without_gate` / `.not_running` / `.tripwire` /
`.duplicate_request` / `.peer_refused` / `.token_refused` / `.plugin_changed` / `.socket_failed` /
`.handler_failed`, `antigravity.permission_mode.gate_refused` (`reason`), `antigravity.unattended_ask_downgraded`,
`antigravity.config_trust_offered` / `_used` / `_stale` / `_revoked` (`reason`) / `_cancelled` / `_save_failed`,
`antigravity.config_trusted` (`chat_id`, `sender_id`, `fp`), `antigravity.trust.load_failed` / `.save_failed`,
`handle.prespawn_buttons_dropped`,
`permission.unattended_deny` (`engine=antigravity`, `permission_mode=ask`), `antigravity.steer.queued` / `.injected` / `.delivered` (`step`), `ask_question.shown` /
`.answered` / `.withdrawn` (`engine=antigravity`),
`antigravity.background.started` / `.finished` (`task_id`, `status`, `attribution=fifo` for a subagent) / `.outlived`
(a command still running when the answer arrived), `antigravity.quota.fetched` / `.failed`,
`antigravity.credits.fetched` / `.failed`, `antigravity.context.window_miss` (DEBUG, once per run: the model has
no known window) / `.over_window` (INFO, once per run: more tokens than the table's window, shown as 100 %). `runner.completed`
carries `context_pct` when a percentage was shown. Live sessions (#977): `antigravity.live_session.eligible` (`warm`,
`reason`), `.written` (`command_uuid`, `queued`), `.injected` (from `live_followup`), `.turn_started`, `.closing` /
`.closed` (`reason`, `turns`), `.continue_closed`, `.options_changed`, `.inject_unavailable`, `.config_changed`,
`.steer_window_closed`, `.abs_cap_deferred`, `.close_escalated`, `.followup_turn_timeout`, `.died_unexpectedly`
(WARN), `.listener_failed`, `.settings_load_failed`.

## See also

- [Stream JSON cheatsheet](stream-json-cheatsheet.md) and [Untether events](untether-events.md)
- [Switch engines](../../../how-to/switch-engines.md) — install and sign-in
- [Error reference](../../errors.md) — hints for common errors
