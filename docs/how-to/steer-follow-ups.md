# Steer a running agent

When Claude Code (or Codex, or Antigravity CLI) is halfway through a task and you think of something else — "also check the logs", "use the staging database instead" — you have two choices for the message you send from [Telegram](https://telegram.org):

- **queue** (the default) — the message waits until Claude's current turn finishes, then runs as the next turn.
- **steer** — the message goes straight into the run that is already working. Claude reads it at its next step (the next time a tool finishes) and folds it into the answer it is producing.

Steer works on **Claude Code**, **Codex** (app-server transport only) and **Antigravity**. Claude needs a live session, which means a permission mode is set (`/planmode` or `/config` → Permission mode) and `[watchdog] live_sessions` is on (the default). Codex needs `transport = "app-server"` under `[engines.codex]`: the message goes into the running turn through Codex's own steer request. Antigravity needs [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) on the host: the message goes into the agy run that is working, before agy's next step. OpenCode, Pi and Codex on the default `exec` transport always queue.

**Codex differences.** Codex reads a steer at its next step, including in the middle of a command, and folds it into the same turn. It can't take one while it is compacting the conversation (after `/compact` or on its own): the message queues and runs once compaction ends. After an answer the Codex process stays open for about a minute (a live session, `[watchdog] post_result_limbo_grace`), so a message sent then runs as the next turn in that same process, replying to its own message, with no `Steered` acknowledgement. The session closes by itself when idle, on `/cancel` or `/new`, or when the chat's model, mode or project changes; the next message resumes the same conversation. If Codex stops unexpectedly between turns you get `⚠️ The Codex session ended unexpectedly`. A background command Codex left running stops when the session closes. Cron and webhook runs never stay open.

**Antigravity differences.** A steer only reaches an agy turn that is still working. With live sessions on (`live_sessions = true` under `[antigravity]`, off by default; Workspace and Full access chats), a message sent in the minute after an answer runs as the next turn in the same agy process, with no `Steered` acknowledgement; otherwise it starts agy again on the same conversation. If agy has finished its turn and is only waiting for background work, the reply says it will read your message when that work finishes. If agy has already started writing its final answer (no further step), the steer doesn't reach it and you get `⚠️ The session ended before this message ran — please send it again.` after the run.

<!-- TODO: capture screenshot: antigravity-steer-received — an Antigravity chat with Follow-up set to steer: a message sent mid-run answered "↪️ Steered into the current run.", and the run's progress message showing the `↪️ steer received: …` row -->
<!-- <img src="../assets/screenshots/antigravity-steer-received.jpg" alt="Antigravity run taking a steered message, with the steer received row in its progress message" width="360" loading="lazy" /> -->

## Steer one message

Send `/steer` followed by your text while a run is working:

```
/steer also tell me the hostname
```

You'll get `↪️ Steered into the current run.` as a reply. Once Claude has read it, the run's progress message shows a `↪️ steer received: also tell me the hostname` row, and the final answer covers both the original request and the steer.

If Claude has already finished its turn when the message arrives (the session is idle), there is nothing to steer: the message simply runs as the next turn and its answer replies to it — no `Steered` acknowledgement.

If the steer arrives after Claude's last tool call (it is already writing its answer), Claude finishes the first answer and then answers the steer as its next turn — you get a second reply, threaded under your `/steer` message. Nothing is lost either way.

## Queue one message

`/queue <text>` sends a message the normal way even when steer is the default:

```
/queue when you're done, write a summary
```

## Make steer the default

- **Chat** — send `/steer` with no text, or open `/config` → **↪️ Follow-up** and pick **Steer**. Every plain message you send while Claude is working is steered.
- **Forum topic** — send `/steer` inside the topic to set it for that topic only.
- **Everywhere** — set the default in `untether.toml` (applies without a restart when `watch_config = true`):

```toml
[transports.telegram]
followup_mode = "steer"
```

Send `/queue` (no text) or pick **Queue** in `/config` to switch back. **Clear override** in `/config` → **↪️ Follow-up** returns the chat to the `untether.toml` default; the button is there in any chat with its own setting, even on an engine that can't steer ([#1721](https://github.com/littlebearapps/untether/issues/1721)). In a group, only admins can change the default, whether with a bare `/steer` or `/queue` or in `/config`; anyone allowed to use the bot can still send `/steer <text>` or `/queue <text>`.

Voice notes follow the default: a transcribed voice note sent to a steer chat is steered.

## What always queues

- Files, photos and albums (they need saving before the prompt exists)
- Forwarded messages
- Commands
- A message sent while Claude is asking you a question — a plain-text reply answers the question instead
- A message sent to Claude while a plan is waiting for your answer (its **Approve Plan** card), `/steer <text>` included. Claude would only read it after you approve, and act on it with no new card. Answer the card first ([#1822](https://github.com/littlebearapps/untether/issues/1822)). A message steered in while Claude was still planning, which it hasn't read by the time the plan is done, sends that plan back once: the progress message says `↩️ Plan sent back: Claude hadn't read your last message yet`, and you get a card for the updated plan. If the message still isn't reported as read by then, the card says `⚠️ Claude hasn't read your last message yet; it may act on it after you approve.`
- A message sent after the chat's permission mode, model, reasoning, other `/config` run settings or project changed while a run was working, `/steer <text>` included. The running turn keeps its old settings, so the message starts as soon as that turn ends, with the new ones ([#1824](https://github.com/littlebearapps/untether/issues/1824)). A cron or webhook run has settings of its own: only its permission mode and folder are compared with the chat's

## Change a message you've already sent

Editing a message in Telegram changes nothing: Untether doesn't see edits, so the text you first sent is what runs, even if it was still queued ([#1784](https://github.com/littlebearapps/untether/issues/1784)). To change a queued message, tap **cancel** on its queued card (or reply `/cancel` to that card), then send the new text. A message still waiting for the chat's first run to start its conversation has no queued card: `/cancel` or `/new` then drops it along with that run.

## When a steer can't be delivered

The message is queued as normal and Untether tells you why:

| Reply | Meaning |
|---|---|
| `↪️ Steer isn't supported on opencode — queued instead.` | The chat's engine can't take a steer (OpenCode or Pi). |
| `↪️ Codex steers on the app-server transport (transport = "app-server" under [engines.codex]) — queued instead.` | Codex on the `exec` transport ([#1524](https://github.com/littlebearapps/untether/issues/1524)). |
| `↪️ Steer needs Untether's agy plugin on this host (untether agy-gate install) — queued instead.` | Antigravity without the plugin. |
| `↪️ The Antigravity turn is still starting, so it can't take a message yet — queued; it runs when this turn ends.` | Antigravity: the run hasn't started agy's conversation yet (the first few seconds), so there is nothing to steer into ([#1077](https://github.com/littlebearapps/untether/issues/1077)). |
| `↪️ No running Antigravity turn to steer — queued instead.` | Antigravity: the run has already sent its answer, or its hooks aren't reaching Untether. |
| `↪️ No running Codex turn to steer — queued instead.` | Codex: the turn hasn't started yet, or the run is just ending. |
| `↪️ No live Claude run to steer — queued instead.` | The session has no permission mode (legacy mode can't take input mid-run), live sessions are off (`[watchdog] live_sessions = false`), or there is no session to steer into (for example handoff mode with nothing stored). |
| `↪️ That session belongs to another chat or topic, so it isn't steered — queued instead.` | The message named a session (a typed or quoted `--resume` line) that a run in another chat, or another topic of a forum group, last used. A steer only reaches a session run from the same chat and topic; the queued message resumes the session as its own run once the other chat's process has closed ([#1591](https://github.com/littlebearapps/untether/issues/1591)). |
| `↪️ The current run is ending — queued instead.` | The run was cancelled or is shutting down, or (Codex) the turn ended or Codex refused the steer, for example while it compacts. |
| `↪️ Settings changed since this run started, so this is queued and starts with the new ones.` | The chat's mode, model, reasoning or project no longer matches the running turn (see above). Also shown while an approved plan is carried out in a chat that is still in Plan first: your message is planned after that run. |
| `↪️ A plan is waiting for your answer on its card, so this is queued. It runs once you've answered and that turn has ended.` | Claude's plan card is open. To change the plan, tap **Deny** (or **Let's discuss** on an outline card): the queued message then runs next. |
| `↪️ You sent this before the plan was approved, so it isn't part of it — queued; it runs when this turn ends.` | You tapped **Approve Plan** just after sending the message (or before a voice note was transcribed). It never joins the turn that carries out the plan; in a plan chat it's planned next, with a card of its own ([#1822](https://github.com/littlebearapps/untether/issues/1822)). A message sent after the approval is steered as usual. |
| `↪️ Earlier messages are still waiting to run — queued behind them.` | A message you sent earlier is still queued for this session, so this one waits its turn behind it instead of jumping ahead into the current run (`/steer <text>` still steers) ([#1164](https://github.com/littlebearapps/untether/issues/1164)). |

In a forum group, "running" means running in the topic you sent the message in (General counts as its own topic); a run in another topic doesn't produce a notice ([#990](https://github.com/littlebearapps/untether/issues/990)). Likewise a `/<engine>` message for a different engine from the busy run (say `/codex …` while Claude Code is working) starts on its own without a notice ([#1177](https://github.com/littlebearapps/untether/issues/1177)).

You only see these when your message really waits behind a run: in a steer chat once per run, and for every `/steer <text>`. With nothing running, or when the busy run works on another conversation (another project, or a webhook's own run), the message starts straight away and there's no reply ([#1821](https://github.com/littlebearapps/untether/issues/1821)). Two cases have no note: while Claude is waiting on a question (`AskUserQuestion`) the text is queued silently, and if your settings changed while the session was idle, the new run posts its own notice when it restarts the session with them.

## When a follow-up didn't run

In either mode, one notice can appear on a follow-up after the run ends:

| Reply | Meaning |
|---|---|
| `⚠️ The session ended before this message ran — please send it again.` | The follow-up was written into the session, but the session ended before Claude started it. It did not run. |
| `⚠️ Codex stopped before it read this message — please send it again.` | The run was stopped or failed before Codex got to your message, or to your answer to its question ([#1876](https://github.com/littlebearapps/untether/issues/1876)). |

`/cancel` on a run doesn't drop a follow-up already queued behind it: it runs next, so you don't need to send it again. If you send `/cancel` just as an answer lands, though, the follow-up may already have gone into the open session. It's then stopped before it starts, its card shows the notice above, and your next message carries on in the same conversation ([#1765](https://github.com/littlebearapps/untether/issues/1765)). If Claude had already begun on it, the card says `cancelled` instead: look at what it has done before you send it again ([#1923](https://github.com/littlebearapps/untether/issues/1923)). `/new` does drop it: its queued card changes to `🗑️ Dropped 1 message sent just before /new — send it again if you still need it.`, so nothing you sent before `/new` carries on in the old conversation ([#1717](https://github.com/littlebearapps/untether/issues/1717)). For `/cancel` the one exception is a chat's first run that hasn't started its conversation yet (below). An answer you tapped on Codex's question card, still waiting behind a run, has no queued card: reply `/cancel` to the question to drop it.

On Antigravity in Workspace or Plan first, a queued follow-up is held when agy's own config files (such as `.agents/hooks.json`) changed during the run before it. If you `/cancel` a run that had changed them, a message names the files. A held card says `⏸ Held: …`. Check those files, then tap **Run anyway**, or send a new message: the held ones run first, in order. See [Antigravity: hooks, plugins and MCP servers](../reference/runners/antigravity/runner.md#agy-hooks-plugins-and-mcp-servers).

A message you send while the chat's first run is still starting (a new chat, or straight after `/new`, before the engine has opened its conversation) waits for that run and then continues the same conversation, whether the chat is set to Queue or Steer. It never starts a second conversation alongside the first ([#1157](https://github.com/littlebearapps/untether/issues/1157)). If the first run fails before it starts a conversation, the waiting message starts one. If you `/cancel` the first run or send `/new` before it has started its conversation, the waiting message is dropped too (even one sent just before, still showing its "queued instead" notice), and you get `🗑️ Dropped 1 message sent just before /cancel — send it again if you still need it.`

## Related

- [Inline settings menu](inline-settings.md) — the `/config` Follow-up page
- [Interactive approval](interactive-approval.md) — a steer sent while a tool approval is pending is read after the tool is approved or denied (a plan approval is different: see above)
- [Commands reference](../reference/commands-and-directives.md)
- [Claude runner: live sessions](../reference/runners/claude/runner.md#live-sessions-776)
