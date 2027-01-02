# Interactive approval

When Claude Code runs in permission mode, Untether shows inline buttons in Telegram so you can approve or deny tool calls from your phone. Antigravity CLI gets its own approval buttons in **Ask me** mode and a plan card in **Plan first**; see [Antigravity CLI — Permission mode](#antigravity-cli-permission-mode). Codex CLI on the app-server transport has approval cards, a plan card in **Plan first** and question buttons; see [Codex CLI — Approval policy](#codex-cli-approval-policy). Most of this page describes Claude Code.

## When buttons appear

What raises a button depends on the permission mode:

- **Plan mode** (`plan`) — when Claude Code wants to **exit plan mode** (ExitPlanMode), **ask you a question** (AskUserQuestion), or tries an edit before you approve the plan.
- **`plan-auto`** — questions, plus anything Claude Code itself asks about (see below). Untether approves the plan itself, and the edits that carry it out.
- **`auto`, `bypassPermissions`** — questions, plus anything Claude Code itself asks about; there is no plan step.
- **`dontAsk`** — nothing: only pre-approved tools run, and anything that would ask (questions included) is denied.
- **Accept edits** (`/planmode off`) and `default` / `manual` — any action the mode doesn't cover asks for approval, whatever the tool ([#749](https://github.com/littlebearapps/untether/issues/749)).

In the autonomous modes (`plan`, `plan-auto`, `auto`, `bypassPermissions`), Claude Code still hands some requests back to the host on purpose: one of your `permissions.ask` rules, a hook that answers `ask`, a risky `rm` its safety check can't rule out, or, in `auto`, an action its classifier blocked several times in a row. Untether shows Approve / Deny for these instead of approving them for you ([#882](https://github.com/littlebearapps/untether/issues/882)); routine work doesn't reach Untether in those modes, so no extra buttons appear for it. A few requests are marked by Claude Code as needing you at the session itself (for example an MCP tool flagged `requiresUserInteraction`). Untether denies those in every mode and shows the `claude --resume` line so you can finish them in a terminal. Cron and webhook runs deny all of these.

With **Diff preview** turned on in `/config`, an Edit, Write or Bash request that reaches Untether in one of these autonomous modes waits for a tap, with the diff, instead of being approved for you. Which requests reach Untether is up to Claude Code and the mode ([#1147](https://github.com/littlebearapps/untether/issues/1147)):

- **`plan`** — an edit or command Claude tries before you approve its plan.
- **`plan-auto`** — only one tried before the plan is approved for you; the edits that carry out the plan run.
- **`auto`** — only what Claude Code still asks about: protected files, or actions after its classifier has blocked several in a row. It approves edits inside the project itself.
- **`dontAsk`**, **`bypassPermissions`** — almost nothing.

Once you approve a plan, or one held edit, the rest of that reply runs without asking.

A **background agent** can ask for approval after Claude has already replied — for example when a hook asks you to confirm one of its commands. That request arrives as its own message, with the same buttons, the agent's task and the reason it's asking. It's sent again after 10 minutes and then every 30 minutes while it waits (each copy replaces the last), and it's removed once you answer.

## The approval buttons

When a permission request arrives, you see a message with the tool name and a compact diff preview, plus buttons. When Claude Code says why it's asking (a hook, a permission rule or the auto-mode classifier), that reason follows on a `Reason:` line ([#939](https://github.com/littlebearapps/untether/issues/939)). In Claude Code's **auto** mode a card is always an exception, so it reads *Claude's auto mode needs your OK* and always gives a reason, even when Claude Code sends none ([#1816](https://github.com/littlebearapps/untether/issues/1816)):

| Button | What it does |
|--------|-------------|
| **✅ Approve** | Let Claude Code proceed with the action (reads **✅ Approve Plan** on an ExitPlanMode request) |
| **❌ Deny** | Block the action and ask Claude Code to explain what it was about to do |
| **📋 Pause & Outline Plan** | Stop Claude Code and require a written plan before continuing (only appears for ExitPlanMode) |
| **💬 Let's discuss** | Talk about the plan before approving or denying (only appears after outline is written) |

Buttons clear immediately when you tap them — no waiting for a spinner.

The request the buttons answer is always on the card, however many steps come after it and whatever `max_actions` says. When space is short, other steps are shortened or left out first, oldest first, and the card says how many ([#1816](https://github.com/littlebearapps/untether/issues/1816)). A long command, diff or input is shortened, and the card says how much isn't shown. If the card runs out of room for the request itself, it says how much is missing and has no **Approve** button: deny it and ask for smaller steps ([#1823](https://github.com/littlebearapps/untether/issues/1823)).

<img src="../assets/screenshots/approval-buttons-howto.jpg" alt="Approval message with Approve / Deny / Pause & Outline Plan buttons" width="360" loading="lazy" />

<div markdown>

!!! untether "Untether"
    ▸ Claude needs your OK - tool: Edit (file_path=src/main.py)

    ```diff
    📝 src/main.py
    - import sys
    + import sys
    + from pathlib import Path
    ```

<div class="tg-buttons">
<span class="tg-btn">✅ Approve</span>
<span class="tg-btn">❌ Deny</span>
</div>

</div>

## Diff previews

For tools that modify files, the approval message includes a compact diff, shown as a `diff` code block, so you can see what's about to change before deciding:

- **Edit**: 📝 file path, removed lines (`- old`) and added lines (`+ new`), up to 4 lines each
- **Write**: 📝 file path, then the first 8 lines of content to be written (as `+` lines)
- **Bash**: `$ command` (up to 1,000 characters; a longer command ends with `…(N more characters not shown)`), plus a ⚠️ line when it asks to run outside the sandbox
- **Any other tool** (WebFetch, MCP tools, NotebookEdit, Task…): its input as a `json` block of up to 600 characters, with the same `…(N more characters not shown)` line, because Approve allows exactly that input. Edit and Write get the same block when their diff isn't shown (diff preview off, or a card rescued after a restart), with a ⚠️ line when it is cut ([#1932](https://github.com/littlebearapps/untether/issues/1932)). The input is shown unredacted, so a token in a tool's arguments is visible to everyone in the chat ([#1586](https://github.com/littlebearapps/untether/issues/1586))

Invisible characters that can reorder or hide text (bidi overrides and isolates, zero-width spaces) show as `\u202e` and the like inside these blocks, in the tool name and in the reason line, and count towards the cut.

Long lines are cut at 60 characters and say how many more there are, and a `…(N more added)` line says how many lines were left out, with a ⚠️ line below it, as for a long command. A file that would be written without any content, or with only blank lines, is named, with whether that empties an existing file or creates an empty one, also with diff preview off ([#1886](https://github.com/littlebearapps/untether/issues/1886)). Codex's cards say the same for an edit that removes everything in a file ([#1932](https://github.com/littlebearapps/untether/issues/1932)). An edit that replaces every match in the file says so ([#1834](https://github.com/littlebearapps/untether/issues/1834)). Before v0.36.0 the preview was rendered as Markdown, so an added `+ x` line could show up as a `- x` bullet; it is now a fenced block that keeps every line as written ([#855](https://github.com/littlebearapps/untether/issues/855)).

This lets you make informed approve/deny decisions without leaving Telegram.

You can toggle diff previews on or off via `/config` → **Diff preview**. With no setting, `/config` shows it as **default**: approval messages include the diff, but nothing waits for a tap just to show one. Switched off, Edit and Write show the tool name, file and buttons only — no inline diffs; Bash commands and other tools' inputs are still shown, since they say what Approve allows. Switching it on also makes an Edit, Write or Bash that reaches Untether in an autonomous mode wait for a tap; [When buttons appear](#when-buttons-appear) lists which ones do in each mode. Off is useful on slow connections or when you trust the agent enough to skim by tool name alone. In Accept edits (`/planmode off`) and manual, On adds no wait: Claude Code asks you itself about the tools it doesn't run on its own, and in Accept edits, edits inside the project still run without a tap. `/config` says what On holds in the chat's permission mode ([#1147](https://github.com/littlebearapps/untether/issues/1147)).

Antigravity CLI has the same toggle for [Ask me](#antigravity-ask-me) once Untether's agy plugin is installed ([#1090](https://github.com/littlebearapps/untether/issues/1090)). It only changes Ask me's cards: **on** makes edits inside the project ask too, with the diff; **off** leaves the diff off (an edit card still names the file, and a shell command always shows).

!!! untether "Untether"
    ▸ Claude needs your OK - tool: Edit (file_path=src/main.py)

    ```diff
    📝 src/main.py
    - import sys
    + import sys
    + from pathlib import Path
    ```

<img src="../assets/screenshots/approval-diff-preview.jpg" alt="Approval message with compact diff preview showing removed and added lines" width="360" loading="lazy" />

!!! note "After plan approval"
    When you approve a plan outline (see [Plan mode](plan-mode.md#auto-approval-after-plan-approval)), diff previews are skipped for the rest of that reply — tools are auto-approved since you already reviewed the plan. Your next message gets diff previews again.

## Answering questions

When Claude Code calls `AskUserQuestion`, Untether renders the question with interactive option buttons in Telegram:

- **Option buttons** — one per row, up to four. Tap any option to answer instantly. Claude Code receives your choice and continues.
- **"Other (type reply)"** — tap this to type a custom answer. Send your reply as a regular message and Untether routes it back to Claude Code.
- **Multi-question flows** — if Claude Code asks multiple questions, they appear one at a time (e.g. "1 of 3"). Tap or type an answer to each; a typed message answers the question on screen and the next one follows ([#1818](https://github.com/littlebearapps/untether/issues/1818)). A message you sent before the next question was on screen, or less than 2 seconds after it appeared, isn't taken as its answer, in the same request or another one and however late Untether gets to it: you're asked to read the question and send your answer again. The same goes for a message sent within 2 seconds of any answer in the same chat or topic, typed or tapped, also one part-way through a series. This is only about plain messages: a reply to the question's own card or notification counts at once (if that card has just moved on to it, after the 2 seconds), and so does whatever you type after tapping **Other**. A button from an earlier question does nothing ([#1817](https://github.com/littlebearapps/untether/issues/1817)).

A plain message always counts as the answer while a question is open. These don't, and run as a new prompt instead ([#1827](https://github.com/littlebearapps/untether/issues/1827)):

- `/steer <text>` and `/queue <text>`: queued until the question is answered. The exception is a question Codex asks without stopping its turn: `/steer <answer>` goes straight in and answers it, if you're allowed to answer ([#1850](https://github.com/littlebearapps/untether/issues/1850)); with several of those open, use their buttons. A question that stops the turn, as in Plan first, isn't answered that way: the text reaches Codex later as an ordinary message, so never send a password or key with `/steer`
- a message that starts with a directive, such as `/codex fix the tests` or `@feature/x fix the tests`
- a reply to a message from another conversation (with `show_resume_line = false`, only while that conversation is still running)

After you tap **Other (type reply)**, whatever you type next is the answer to that question, even if it looks like a directive or another question is waiting. In a group that goes for the person who tapped it. With several questions open, a plain message answers the oldest one; reply to a question's card, its notification, its reminder or the *Type your answer* message to answer that one. A reply to a message about something else, such as an earlier question, isn't recorded: you're told which question is open. A reply to an approval's notification is never taken as the answer to a question: it's an ordinary message. The confirmation then names the question ([#1818](https://github.com/littlebearapps/untether/issues/1818)).

A question too long for one Telegram message says so and has no option buttons: type your answer.

Toggle ask mode on or off via `/config` → Ask mode. When off, questions are auto-denied and Claude Code proceeds with defaults.

**Antigravity** asks through its own `ask_question` tool, and you get the same card: option buttons, **Other (type reply)**, or a text reply. This needs [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) on the host; without it agy skips the question and carries on with its own default. agy shows your answer to the model and the progress row becomes `❓ answered: …`. If nobody answers within 15 minutes, agy is told to use its best judgement and say what it assumed (`⏱️ No answer — agy carried on`). Cron and webhook runs never show the card.

**Codex** asks on the app-server transport, mostly in [Plan first](#codex-plan-first) ([#965](https://github.com/littlebearapps/untether/issues/965)). You get the same card: option buttons, **Other (type reply)**, or a text reply. Recent versions can ask in any mode, and your answer then goes into the run while it waits; if Codex doesn't wait, the question is in its answer ([#1850](https://github.com/littlebearapps/untether/issues/1850)). If you've switched the chat to a stricter permission mode since that run started, your answer isn't sent into it: use `/cancel` or `/new`, then send a new message. The toggle is `/config` → **Questions**. When it's off, and in cron and webhook runs, you get no card: Codex is told that nobody can answer, carries on with its best judgement and says what it assumed ([#1882](https://github.com/littlebearapps/untether/issues/1882)). On the exec transport there are no cards either: the run ends with the question, and you answer with your next message ([details](codex.md#questions)). If Codex marks a question as secret, Untether never repeats your typed answer, shows it in the progress message or logs it; your own message stays in the chat, so delete it yourself if you need to. If a secret answer can't be delivered, don't send it again as a normal message, because it would go to the agent as an ordinary prompt: Codex has to ask again. If a settings command such as `/planmode on` is still on its way when you tap, it comes first; if it takes too long (15 s), a message in the chat asks you to answer again; `/cancel` or `/new` in that time drops the answer, and a message says so ([#1922](https://github.com/littlebearapps/untether/issues/1922), [#1924](https://github.com/littlebearapps/untether/issues/1924)).

<img src="../assets/screenshots/ask-text-reply-howto.jpg" alt="AskUserQuestion with option buttons and &quot;Other (type reply)&quot;" width="360" loading="lazy" />

<div markdown>

!!! untether "Untether"
    ❓ Which test framework should I use?

<div class="tg-buttons">
<span class="tg-btn">pytest</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">unittest</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">Other (type reply)</span>
</div>

</div>

## Tapping a button twice, or too late

Each request can be answered once. A second tap (yours or someone else's in a group) doesn't send anything to Claude Code; you get a popup instead ([#685](https://github.com/littlebearapps/untether/issues/685), [#684](https://github.com/littlebearapps/untether/issues/684)):

- **Already answered — approved** (or `denied`, …) — the toast says what the first tap did; nothing is posted in the chat ([#945](https://github.com/littlebearapps/untether/issues/945))
- **No longer needed** — the engine withdrew the request, for example because the turn ended; its buttons are removed
- **This request has expired** — a newer request replaced it, or Untether no longer knows about it (for example after a restart). The card keeps its text and loses its buttons ([#1935](https://github.com/littlebearapps/untether/issues/1935))

Once you answer, the message can shrink to just its **cancel** button, right where Approve was. So for 2 seconds after you tap an approval, question or plan button, and again for 2 seconds once those buttons have gone, a tap on cancel on that same message doesn't stop the run; a popup says so. In a busy group the buttons can take a few seconds to go. The same goes for the run's progress message when you tap a button under its plan outline. Tap cancel again if you meant it. A typed `/cancel` always works at once ([#1738](https://github.com/littlebearapps/untether/issues/1738)).

The 2 seconds count from when your tap reached Untether, so a tap that waited while Untether was busy is judged by what was on screen then. The same 2 seconds protect the next request. When several are waiting, or a question card has more than one question, the buttons move on as soon as you answer, so a quick second tap could answer something you haven't read. That tap does nothing except show *That's a new request: check it, then tap again* ([#1833](https://github.com/littlebearapps/untether/issues/1833)). It's the same when the buttons change by themselves, for example because the agent withdrew its request.

Buttons only work in the chat they were posted in: a forged approval sent from another chat reads as expired and changes nothing ([#388](https://github.com/littlebearapps/untether/issues/388)).

An unanswered request waits for you: Claude Code has no deadline on it, and Untether no longer denies it after 5 minutes ([#844](https://github.com/littlebearapps/untether/issues/844)). You get reminders while it waits, and the session closes at its 4-hour cap.

## Who can answer in a group

In a chat with several allowed users, any of them can answer any request by default. Set `approval_originator_only = true` under `[transports.telegram]` to accept approvals and question answers only from the person whose message started the run; anyone else gets `Only the person who started this run can answer this.` Cron, webhook, `/at` and loop runs have no originator, so any allowed user can still answer them ([#388](https://github.com/littlebearapps/untether/issues/388)). To name who may answer at all, list them in `approver_user_ids` under `[transports.telegram]`: anyone else gets `Only approvers can answer this.` and the request stays pending, on every run including cron, webhook, `/at` and loop runs. Empty (the default) keeps the behaviour above ([#1133](https://github.com/littlebearapps/untether/issues/1133)). See [Group chat](group-chat.md#only-the-person-who-started-the-run-can-approve-opt-in).

## Push notifications

When approval buttons appear, Untether sends a separate notification message so you don't miss it — even if your phone is locked or you're in another app. It names the tool, or the start of the question, with keys and tokens masked ([#1816](https://github.com/littlebearapps/untether/issues/1816)).

When several requests are waiting, answering one moves the buttons on to the next. If that one is still unanswered about 5 seconds later, a new notification replaces the old one, so you get no extra pings while you tap through several in a row ([#1793](https://github.com/littlebearapps/untether/issues/1793)).

## Ephemeral cleanup

Approval-related messages (notifications, button messages) are automatically deleted when the run finishes, keeping your chat clean. In a live session each turn's go at its own final answer, and the notes on a background agent's request go within about a minute of your answer ([#1794](https://github.com/littlebearapps/untether/issues/1794)).

## Auto-approve configuration

Which tools need approval depends on the permission mode. In plan mode only `ExitPlanMode` and `AskUserQuestion` reach you (in plan-auto and auto, only `AskUserQuestion`); every other request that reaches Untether is auto-approved by Untether, unless Diff preview is on. In Accept edits (and `default`/`manual` set in `untether.toml`), every tool Claude Code would prompt for becomes an Approve / Deny message. Allow rules in your Claude Code settings, or `[engines.claude] allowed_tools`, pre-approve tools in any mode. Untether's own default allowlist (`Bash`, `Read`, `Edit`, `Write`) is not sent in the prompting modes, and in auto only `Read` is sent, so Bash, Edit and Write still ask when Claude Code can't honour auto and runs `default` ([#1577](https://github.com/littlebearapps/untether/issues/1577)).

To change this behaviour, adjust the permission mode. See [Plan mode](plan-mode.md) for details.

## Engine-specific approval policies

Claude Code has the fullest set of mid-run approval buttons. Antigravity CLI has them in **Ask me** mode (with Untether's agy plugin on the host) and a plan card in **Plan first**. Codex CLI has them on the app-server transport in **Ask me** and **Ask before writes**, and a plan card in **Plan first**. The other engines offer only pre-run policies that control what the agent is allowed to do before it starts:

### Codex CLI — Approval policy

Toggle via `/config` → **Approval policy**. Which policies you get depends on the transport set under `[engines.codex]`:

| Policy | Transport | What Codex gets | Behaviour |
|--------|-----------|-----------------|-----------|
| **Full auto** (default) | both | exec: no flag; app-server: `approvalPolicy: never`, no `sandbox` | Codex uses your own Codex sandbox setting (`sandbox_mode` in `~/.codex/config.toml`, or the project's trust level). For a trusted project that is usually `workspace-write`, so Codex can edit files there. No prompts. On exec, codex-cli 0.180.0 and later let Codex's own reviewer allow a command outside the project folder or on the network; use Safe, or set `approval_policy = "never"` in `~/.codex/config.toml`, if you don't want that |
| **Safe** | both | exec: `--sandbox read-only` and `-c approval_policy="never"`; app-server: `sandbox: read-only` | Reads and read-only commands only. Edits and writes fail and are reported back to the model; shell network access is blocked. No prompts |
| **Ask me** | app-server | `on-request` + `workspace-write` | Edits files in this project on its own; asks you here before network access, files outside the project, or commands its rules flag |
| **Ask before writes** | app-server | `on-request` + `read-only` | Read-only; asks you before every file change and every command that needs more |
| **Auto-review** | app-server | `on-request` + `workspace-write` + Codex's reviewer | Like Ask me, but Codex's own reviewer decides instead of you (extra Codex usage). Each review shows as a 🛡️ row; nothing waits for you |
| **Plan first** | app-server | `on-request` + `read-only` + Codex's Plan mode | Codex plans without changing anything, then you approve the plan on a card. See [Codex: Plan first](#codex-plan-first) |

Codex asks when an action needs more than its sandbox allows, not before every tool as Claude Code does. To see every
write, pick **Ask before writes**. On the exec transport `codex exec` never asks, so Ask me, Ask before writes and
Auto-review need `transport = "app-server"`: an exec run in one of them stops before it starts and says so (your
session is kept).

**The buttons on a Codex card** (each sends Codex's own answer):

- **✅ Approve**: this once.
- **🔁 Allow for session**: this command (or these files, or this host) without asking again until the Codex session
  closes: about a minute after its last reply, or at the end of the run with live sessions off. On a file card the button
  names the file, or says how many files, and any later edit to them goes through without a card
  ([#1763](https://github.com/littlebearapps/untether/issues/1763)).
- **📌 Always allow `<command prefix>` / `<host>`**: saved to Codex's rules on this host
  (`~/.codex/rules/default.rules`), so it applies to every later Codex session there, including your own terminal.
  Shown only when Codex offers it.
- **❌ Deny**: Codex skips it and carries on.
- **🛑 Stop**: Codex stops the turn. Tell it what to do differently in your next message.

A command card shows the exact command that runs (and Codex's reading of it); a file-change card shows the diff when
**Diff preview** is on or unset. A card Codex no longer needs (the turn ended, or you sent `/cancel`) closes as
"Withdrawn by Codex", and a late tap changes nothing. In group chats, `approval_originator_only` applies as for
Claude.

**Projects Codex doesn't trust.** Ask me and Auto-review need to write in the project. Unless the project has a
`trust_level = "trusted"` entry in `~/.codex/config.toml`, Untether runs these read-only and says so: with no entry, a
writable sandbox would make Codex trust it for this and future chats, and a project marked `trust_level = "untrusted"`
is one you declined to trust (it used to get a writable sandbox; [#1581](https://github.com/littlebearapps/untether/issues/1581)).
Add or change the entry yourself to allow writes; Untether never trusts a project for you. Codex looks for an entry for the working folder, then for its git repo root, and never a
parent folder: a repo nested inside a trusted folder, a linked worktree or a submodule needs its own
`[projects."<repo root>"] trust_level = "trusted"`. Full auto on app-server follows the same rule. In such a project
Auto-review doesn't use Codex's reviewer: when Codex asks to write outside the read-only sandbox, the request comes to
you as an approval card, as on Ask me ([#1675](https://github.com/littlebearapps/untether/issues/1675)).

**Cron and webhook runs never ask:** every policy runs with Codex's `never` approval policy, so actions that need
approval fail inside the sandbox and the model is told. If a request still arrives, it is declined and the final
message says so. A trigger in a Safe or Ask before writes chat therefore runs read-only, and its final says so once
(`🔒 unattended … · read-only`); set `permission_mode = "auto"` on the trigger if it should write.

<a id="codex-plan-first"></a>

#### Codex: Plan first

App-server only ([#965](https://github.com/littlebearapps/untether/issues/965)). Send `/planmode on` (or pick **Plan
first** in `/config` → **Approval policy**), then ask for a change as usual:

1. Codex plans in its own Plan mode. It reads the project and changes nothing; anything more than reading raises an
   approval card. The footer says `plan first`.
2. The answer is the plan, followed by a card, "📋 Codex's plan is ready — <title>", with three buttons:
    - **✅ Approve Plan**: Codex carries out the plan in **Ask me** mode, on the same thread. Its footer says
      `ask me` and its answer starts `📋 Plan (approved)`.
    - **❌ Deny**: nothing runs.
    - **💬 Keep planning**: nothing runs. Reply with what to change, and Codex posts a revised plan with a new card. Your next message goes to that plan's conversation and folder, even if the plan came from another branch or project than the chat's ([#1829](https://github.com/littlebearapps/untether/issues/1829)).
3. The chat stays in Plan first, so your next request is planned first too. `/planmode off` goes back to the chat's
   usual policy (Full auto unless `untether.toml` sets another), and your next message takes the thread out of plan
   mode.

Good to know:

- `/planmode plan-auto` approves the plan for you: the card arrives already approved (`plan first (auto)` in the
  footer) and Codex starts carrying it out with no tap.
- If you switch the chat to **Safe** or **Ask before writes** while a plan card is open, that mode wins: **Approve Plan**
  carries nothing out, and the card says *Not carried out — this chat is now in …* and loses its buttons. A card that
  arrives after the switch has none. To go ahead, pick another mode and send a message ([#1962](https://github.com/littlebearapps/untether/issues/1962)).
  A plan you approved before the switch is still carried out; `/cancel` stops it.
- A newer plan replaces the older card, which loses its buttons. If Codex answers without a plan, there's no card.
- A card you leave unanswered also loses its buttons when you send a message after `/planmode off`, or send `/new`.
  It then says `No longer current — it can't be approved any more.`
- Cron and webhook runs in Plan first post the plan and change nothing, with a 🔒 footer. Set
  `permission_mode = "auto"` on a cron that should make the change.
- If the thread is still in plan mode when it shouldn't be (after a restart, say), you get one
  `⚠️ This Codex thread was still in Plan mode…` row; send your message again.
- On the exec transport `/planmode` says plan mode needs the app-server transport. If you switch a chat that used
  Plan first to `transport = "exec"`, send `/new`: exec can't take the thread out of plan mode.


!!! warning "Safe blocks every sandboxed write"
    The read-only sandbox blocks **all** filesystem writes from Codex's commands, not just edits inside the project: caches (`.pytest_cache`, `__pycache__`, `npm`/`uv` caches), build output and `/tmp` too. Tests, builds and package installs fail in Safe. Switch the chat to **Full auto** when you want Codex to run them. MCP tools run outside Codex's command sandbox, so Safe does not restrict what an MCP server does.

!!! note "Before v0.36.0"
    Safe used to pass `--ask-for-approval untrusted`. `codex exec` never applied that flag, so Safe ran exactly like Full auto, and codex-cli 0.149.0+ rejects it outright, so every Safe run failed at startup ([#830](https://github.com/littlebearapps/untether/issues/830)).

<a id="antigravity-cli-permission-mode"></a>

### Antigravity CLI — Permission mode

Toggle via `/config` → **Permission mode**:

| Mode | CLI flag | Behaviour |
|------|----------|-----------|
| **Workspace** (default) | `--mode=accept-edits` `--agent=untether-workspace` | Antigravity reads, creates and edits files in the project. It has no shell, web, MCP or subagent tools, so it can't run commands, and can't delete or rename files. Not a sandbox — see below |
| **Ask me** | `--dangerously-skip-permissions`, once Untether's agy plugin is ready for the project | Reads and in-project edits run on their own; shell commands, web, MCP, browser, subagents, timers, files outside the project and protected files get **✅ Approve / ❌ Deny** buttons with the command or a diff. See [Ask me](#antigravity-ask-me) below |
| **Plan first** | `--mode=plan` `--agent=untether-workspace` | Antigravity reads the project and writes a plan, changing nothing. The plan is posted with **✅ Approve Plan / ❌ Deny / 💬 Let's discuss**; Approve carries it out in Workspace mode. See [Plan first](#antigravity-plan-first) below |
| **Full access** | `--dangerously-skip-permissions` | Every tool is approved, including shell, network and files outside the project. Takes effect from the next new conversation — send `/new` after switching |

Workspace, Plan first and Full access are pre-run policies: headless agy can't stop mid-run to ask by itself. **Ask me** adds per-tool Approve / Deny buttons through [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) (which also gives questions asked with `ask_question` their buttons). Without the plugin `/config` shows **🔒 Ask me — set up**, and a run set to Ask me (for example from `untether.toml`) is refused before it starts rather than run as something else. **Plan first** agy plans and stops, and you answer the plan afterwards. In an Antigravity chat `/planmode on` picks Plan first and `/planmode off` goes back to Workspace.

!!! warning "After switching between Workspace / Plan first and Ask me / Full access, send `/new`"
    agy keeps a conversation on the tools it started with. A conversation that began in Workspace or Plan first keeps its no-shell tools after you switch the chat to **Full access** or **Ask me**, even though the footer says `full access` / `ask me` — in Ask me it then has no shell to ask you about. Send `/new`: the new mode applies from the next new conversation. The `/config` toast says the same (`Permission mode: ask me — send /new if you're switching from Workspace or Plan first`).

    Switching Full access or Ask me → Workspace needs `/new` too. A conversation that began on agy's default tools keeps them, so a shell attempt there is blocked and the turn ends on the ⚠️ notice, which then says to send `/new` (or pick Full access again). The same goes for → Plan first. The toasts say `Permission mode: workspace — send /new if you're switching from Full access or Ask me` (and the same for plan first); moving between Workspace and Plan first, or between Ask me and Full access, needs no `/new` ([#1060](https://github.com/littlebearapps/untether/issues/1060), [#980](https://github.com/littlebearapps/untether/issues/980)).

#### Antigravity: Ask me

**Ask me** ([#980](https://github.com/littlebearapps/untether/issues/980)) is the closest Antigravity gets to Claude Code's approval buttons. It needs [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) on the host: agy runs with all its tools (`--dangerously-skip-permissions`, its default agent), and the plugin holds every tool call until Untether answers. Untether never passes that flag for Ask me unless the plugin is installed, unedited and loaded by agy for the project.

- **Runs without a card:** reading, listing and searching files inside the project, and creating or editing files there (plus agy's own notes for the conversation).
- **Asks first:** reading files outside the project, shell commands, web fetches and searches, MCP tools, browser actions, subagents and timers; files outside the project; protected files in it (`.agents/`, `.git/`, `.gemini/`, `.claude/`, `.github/workflows/`, `.husky/`, `.untether-outbox/`, `.mcp.json`, `.envrc`, `.vscode/`, `.pre-commit-config.yaml`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.env` files and keys); Untether's own files; and any tool Untether doesn't know yet. (With `/config` → **Diff preview** on, in-project edits ask too, with the diff; [#1090](https://github.com/littlebearapps/untether/issues/1090).) A path that goes through a symlink, or a file with a second hard-linked name, always asks (the card says where it really resolves): approving a shell command can create links that change what a later "in-project" path means.

The card reads like Claude's:

<div markdown>

!!! untether "Untether"
    ▸ Permission Request [agy] - shell command
    $ `npm test`
    in packages/api · moves to the background after 5 s if still running
    Reason: Ask me checks with you before anything not on its safe list.
    agy says: Run the test suite

<div class="tg-buttons">
<span class="tg-btn">✅ Approve</span>
<span class="tg-btn">❌ Deny</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">✅ Always allow this command here</span>
</div>

</div>

An edit shows the file and the lines added and removed (`📝 src/app.py`, `-` / `+`); a write or read outside the project says `(outside this project)`; a command that starts a daemon warns that it keeps running after the turn; a subagent's call says `from subagent: <role>`. agy's own description comes last and is only agy's words — the lines above it are what will actually run.

- **✅ Approve** runs the tool. **✅ Always allow this command here** (shell commands only) also lets the exact same command, in the same folder, run without asking for the rest of the conversation; it is forgotten on `/new`, a switch to another mode or a restart.
- **❌ Deny** blocks it: agy is told you refused and not to retry, and the step reads `blocked: denied in Telegram`.
- **No answer** within 15 minutes (or `[antigravity] approval_timeout_s`) blocks it too, and the card reads `⏱️ Timed out: denied after 15 min`.

Reminders, push notifications and [who can answer](#who-can-answer-in-a-group) work as for Claude Code. Cron runs get Ask me only from their own `permission_mode = "ask"`; with nobody to tap, everything that would ask is denied at once and the answer ends with a `🔒 unattended` footer. A chat's Ask me runs scheduled runs as Workspace.

Ask me is refused (nothing runs) when the plugin isn't ready for the project, when the project contains Untether's own code, or when agy loads hooks, plugins, agents or MCP servers there that Untether doesn't manage — those run commands without asking. In that last case, if you set the config up yourself, a chat admin can tap **🔓 Trust current config…** on the reply and confirm, and Ask me then runs there until the config changes [#1032](https://github.com/littlebearapps/untether/issues/1032). The reply says which and what to do; see [Troubleshooting](troubleshooting.md#antigravity-ask-me-is-refused).

#### Antigravity: Plan first

Pick **Plan first** in `/config` → **Permission mode** (or send `/planmode on`), then ask for a change as usual:

1. Antigravity looks around the project and writes a plan. Nothing in the project changes; agy itself blocks
   project edits in a plan run.
2. The answer shows the plan (`📋 Plan — implementation_plan.md` and the plan text), then a card with three
   buttons:
    - **✅ Approve Plan** — Antigravity carries out the plan in Workspace mode: it edits files in the project, with
      no shell. A new run starts in the same conversation; its footer says `workspace · plan approved` and its
      answer starts `📋 Plan (approved)`.
    - **❌ Deny** — nothing runs. Send a message to keep planning, or `/new` to start over.
    - **💬 Let's discuss** — nothing runs. Reply with what to change; Antigravity rewrites the plan and posts a new
      card.
3. The chat stays in Plan first, so your next request is planned again first. Switch back with `/planmode off` or
   `/config`.

<!-- TODO: capture screenshot: antigravity-plan-first-card — the end of an Antigravity Plan first answer (`📋 Plan — implementation_plan.md` and plan text) followed by the card with ✅ Approve Plan / ❌ Deny / 💬 Let's discuss -->
<!-- <img src="../assets/screenshots/antigravity-plan-first-card.jpg" alt="Antigravity Plan first answer with the Approve Plan, Deny and Let's discuss card" width="360" loading="lazy" /> -->

Good to know:

- Only the newest card for a conversation can be approved, and a card can be answered once. When a newer plan
  replaces a card, the old card loses its buttons and says `Replaced by a newer plan — use the latest card.` If Codex
  went on without a new plan, for example with a question, it says `No longer current` ([#1935](https://github.com/littlebearapps/untether/issues/1935)). Cards
  expire after 24 hours or when Untether restarts; tapping an expired card takes its buttons off. Send a message to
  get a fresh plan.
- As soon as you send a new message, the earlier plan's card is on hold ([#1822](https://github.com/littlebearapps/untether/issues/1822)). If that message is cancelled,
  fails or brings no new plan, you can still approve the earlier one, unless Antigravity had already started
  rewriting the plan. A message sent after leaving Plan first closes the card once it starts. In a Codex chat every
  message does, also if you cancel it after that.
- Approve carries out the plan on that card or nothing. If the plan changed before Antigravity could start, you get
  `⚠️ The plan you approved wasn't carried out` and nothing is changed.
- If Antigravity answers without writing a plan, the answer ends with a note saying so. Reply to keep planning.
- If Antigravity tries to change a file while planning (copying the plan into the project, say), agy blocks it:
  the step shows `⚠️ Blocked: file change` and the answer ends `Plan first doesn't change files until you approve
  the plan.` A file outside the project is blocked as in Workspace.
- Cron and webhook runs in Plan first post the plan and change nothing — nobody is there to approve it. The footer
  says `🔒 unattended … denied plan approval`. Give the cron `permission_mode = "workspace"` if it should make the
  change.
- After switching from **Full access** to Plan first, send `/new`: a conversation that started in Full access keeps
  its shell-capable tools.
- Plan first can't approve into Full access: the approved run is always Workspace.

**What Workspace can and can't do.** Workspace runs use a no-shell agent that Untether manages ([#1037](https://github.com/littlebearapps/untether/issues/1037)). Its tool list is file tools only: view, list, find, grep, write and replace. So:

- Ask for a shell command (tests, `git`, a build) and the command doesn't run. Antigravity answers in plain words that this needs Full access; there is no ⚠️ blocked notice.
- It can't delete or rename files. A "rename" is a copy: the new file is written and the original stays.
- Web fetches, MCP tools and subagents aren't available either.
- Reads and writes outside the project are still blocked by agy, with the notice below.

**The managed agent file.** Untether writes `~/.gemini/config/agents/untether-workspace/agent.md` (agy's user-level custom-agent folder) and passes `--agent=untether-workspace` on Workspace runs. Untether rewrites the file if it is changed, so don't edit it. It does nothing for your own interactive `agy` unless you pick that agent there. If Untether can't write the file, the path is a symlink, or the project defines agy agents or plugins of its own (under `.agents/`), the run goes ahead without the agent and the log has a `antigravity.workspace_agent.unavailable` warning; see [Troubleshooting](troubleshooting.md#antigravity-workspace-agent-file-unavailable). Full access never passes `--agent`.

**When agy blocks a tool.** A read or write outside the project, or of a file agy protects inside it (such as `.env`, `.git` and `.vscode`), isn't carried out. The progress message shows a ⚠️ Blocked row, the turn stops there, and the final reply ends with how to allow it:

!!! untether "Untether"
    ⚠️ Antigravity was blocked from using a protected file or one outside the project — headless runs can't ask for approval, so it stopped there. To allow it: /config → Permission mode → Full access, then /new.

A blocked shell command (a row such as `⚠️ Blocked: shell command (RunCommand) — npm test`) can still happen in a conversation that isn't on the no-shell agent: one started in Full access, or when the agent file is unavailable. Its notice names the shell command and adds an allow-rule hint: "…Full access, then /new, or add an allow rule such as `command(git status)` to agy's settings file." When the conversation started in Full access and the chat is now on Workspace, the notice says that instead: "This conversation started without Workspace's no-shell tools (in Full access, for example), and agy keeps the tools a conversation started with, so it still tried the shell. Send /new to start a Workspace conversation, or pick Full access in /config to let it run."

**Allow rules.** Exact rules in `permissions.allow` in agy's own settings file (`~/.gemini/antigravity-cli/settings.json`), for example `command(git status)`, only matter where agy has a shell tool to block, which is the cases in the paragraph above. A Workspace conversation on the no-shell agent has no shell tool, so an allow rule doesn't give it one; use Full access. Exact commands are the reliable form; prefix patterns don't match consistently in headless runs. When agy's settings carry allow rules, or let it reach files outside the project, Untether shows a ⚠️ row saying so.

**Defaults and scheduled runs.** Set a default with `permission_mode = "full"` (or `"workspace"`, `"ask"` or `"plan"`) under `[antigravity]` in `untether.toml`. Unknown values are rejected at startup, and an unknown stored value runs as Workspace. Cron and webhook runs never inherit Full access or Ask me from the chat or `untether.toml`: a cron gets either only from its own `permission_mode`, and a webhook gets Full access only from its own `permission_mode = "full"` with `allow_unsafe_permission_mode = true` (v0.36.2).

**agy's own settings can override the mode.** If agy's settings file sets `toolPermission` to anything other than `request-review` or `strict` (for example `always-proceed`), agy would approve tools by itself, so Untether refuses to run Workspace and tells you to set it back or pick Full access.

!!! warning "Workspace is not a sandbox"
    Workspace only limits agy's own tool calls. agy hooks, plugins, custom agents and `.agents/mcp_config.json` MCP servers run their own commands in every mode, and a run can write those files for the next run to execute. Untether shows a ⚠️ row when a project carries agy config it doesn't manage, and when a run changes it or another engine's files (such as `.claude/`, `.envrc` or `.github/workflows/`). After agy's config changes, or when Untether can't check it, cron and webhook runs in that project are held until someone sends a message in the chat. This is a warning system with [known limits](../reference/runners/antigravity/runner.md#agy-hooks-plugins-and-mcp-servers), not isolation. Only run Antigravity in projects you trust.

Before you use a Google account sign-in with Antigravity, read the [terms note](switch-engines.md#antigravity-cli). For the rest of the engine (first run, effort, quota, scheduled runs), see [Use Antigravity CLI](antigravity.md).

<a id="gemini-cli-approval-mode"></a>

### Gemini CLI — Approval mode

!!! warning "Deprecated"
    Gemini CLI is deprecated in Untether and no longer supported: it is still included, but gets no fixes and may be removed in a future release. See [Switch engines](switch-engines.md).

Toggle via `/config` → **Approval mode**:

| Mode | CLI flag | Behaviour |
|------|----------|-----------|
| **Read-only** (shown when no mode is set) | `--approval-mode yolo` | **Not actually read-only** — see the warning below |
| **Edit files** | `--approval-mode auto_edit` | File reads and writes OK, shell commands blocked |
| **Full access** | `--approval-mode yolo` | All tools approved — full autonomy |

This is also a pre-run policy. Gemini CLI doesn't have interactive mid-run approval.

!!! warning "Read-only runs with full access"
    With no approval mode set, Untether starts Gemini CLI with `--approval-mode yolo`, so every tool is approved. The **Read-only** button in `/config` only clears the chat's setting, which lands back on that same default; it does not restrict Gemini. Use **Edit files** if you need shell commands blocked. The Gemini engine is deprecated and no longer receives fixes, so it won't get a read-only mode.

Both policies persist per chat via `/config` and can be cleared back to the default. See [Inline settings](inline-settings.md) for the full `/config` menu reference.

## Related

- [Plan mode](plan-mode.md) — control when and how approval requests appear
- [Inline settings](inline-settings.md) — `/config` menu for toggling approval policies
- [Use Antigravity CLI](antigravity.md) — Antigravity setup, permission modes and limits
- [Commands & directives](../reference/commands-and-directives.md) — full command reference
- [Claude Code runner](../reference/runners/claude/runner.md) — technical details of the control channel
