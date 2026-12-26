# Export session transcripts

Untether records session events as they stream from the agent, so you can export a full transcript of any run directly from [Telegram](https://telegram.org) — review what your agent did while you were away, or share the results with your team.

## Export as markdown

Send `/export` in the chat where the run happened:

```
/export
```

Untether replies with the full transcript attached as a Markdown file (`untether-export-<engine>-<session>-<YYYYmmdd-HHMM>.md`), with a one-line summary as the caption ([#418](https://github.com/littlebearapps/untether/issues/418)). The file includes:

- **Usage** — cost, turns and duration (or token counts when the engine reports no cost), labelled `last run` or, for Codex, `thread total` ([#859](https://github.com/littlebearapps/untether/issues/859)). For Antigravity each figure names its own scope, e.g. `38.4s (last run) · 24263 in / 303 out tokens (thread total)` ([#1158](https://github.com/littlebearapps/untether/issues/1158))
- **Engine and model**
- **Action timeline** — each tool call with status and title, plus a line where the agent compacted its context (Claude Code, Codex on app-server and Pi). Thinking and other notes are left out
- **Final answer** — the agent's full response text for each run
- **Later turns** — in a Claude live session, each follow-up you sent into it and each 🔔 background wake turn, under its own `## Turn N (follow-up)` / `## Turn N (background task finished)` heading with its actions and answer

!!! untether "Untether"
    📎 `untether-export-claude-1f0c9a2e-…-20261001-0915.md`

    📄 Session export — claude · 14 events · Markdown<br>
    Session: 1f0c9a2e-…

Opened, the file looks like this:

```markdown
# Session Export: 1f0c9a2e-…
Exported: 2026-10-01 09:15 UTC

**Usage:** $0.4200 · 5 turns · 42.3s · last run

---

## Session Started (claude)
Model: claude-opus-5-5

- ✓ 🔧 Read src/main.py
- ✓ 📝 src/main.py
- ✓ `uv run pytest`

## ✓ Completed

Fixed the import order in main.py and all tests pass.
```

The Markdown file leaves out thinking and most status notes, but keeps finished context compactions and Pi's provider retries. The JSON file keeps those notes too.

The usage line is the most recent run's figure (for a Claude live session, its latest turn's running total for that process); the transcript covers every run and every turn of the session. Codex and Antigravity report token use as a running total for the whole thread, so their token figure is the thread total. Codex's header has only tokens, so it ends `· thread total`; Antigravity's also shows the last run's duration, so each figure is labelled `(last run)` or `(thread total)`.

## Export as JSON

For structured data you can process programmatically, add `json`:

```
/export json
```

You get a `.json` file with the same information in a machine-readable format, suitable for logging, dashboards, or further analysis.

## What gets exported

Untether keeps the **20 most recently active sessions** in memory, across all chats; the least recently active is dropped first. Each chat's latest session with each engine stays even past that limit, up to 100 sessions in all, so busy chats don't push out a quiet one's. A session that is still running is never dropped ([#1789](https://github.com/littlebearapps/untether/issues/1789)). History is lost on restart. The `/export` command exports the chat's most recently *active* session, so a resumed older session counts as the latest ([#417](https://github.com/littlebearapps/untether/issues/417)). It's the most recent session **in the chat**: in a forum group that means the most recent session in any topic of the group, not just the current topic (topic-scoped export is tracked in [#849](https://github.com/littlebearapps/untether/issues/849)).

An export holds only what Untether itself saw: turns you ran in a terminal (after copying a resume line, say) aren't in it, even when the chat later resumed that session. The `Model:` line names the model the engine reported, such as `Model: gemini-4-hydrogen-medium`. When the engine reported none, as in an Antigravity chat that set no model, the line is left out ([#1058](https://github.com/littlebearapps/untether/issues/1058), [#1410](https://github.com/littlebearapps/untether/issues/1410)).

Each session records:

- Start and completion events, plus a boundary for each later turn of a live session (JSON: `{"type": "turn", "phase": "started", "turn": N, "reason": …}`, and that turn's `completed` event carries `turn` and `reason`)
- Every action (tool call) with its kind, title, and status
- The final answer text
- Usage and cost data (when reported by the engine). Claude reports a running total across resumed turns, so its cost is labelled as the session total; turns and duration are the last run's

A command `/cancel` stopped shows as ✗, the same as on the progress card, and the run or live-session turn itself ends with `## ✗ Cancelled`, or `## ✗ Stopped: time limit` when a trigger's time limit stopped it (JSON: an event with `"type": "cancelled"` and `"reason": "cancelled"` or `"max_elapsed"`). If the engine reports its own ending for the stopped turn, as Claude can, that one is shown instead (`## ✗ Failed`) ([#1815](https://github.com/littlebearapps/untether/issues/1815)). Errors, a failed run's answer and every action row (started, finished or failed) have secrets masked as on an error card: keys, tokens and `password=…` style values show as `[secret]`, and URL login details and query values as `[REDACTED]` ([#1715](https://github.com/littlebearapps/untether/issues/1715)). A successful run's answer is exported exactly as the agent wrote it, because masking would break ordinary code and links in it, so check it for secrets before you share the file.

If the latest run was cancelled, it reported no usage, so the Markdown usage line shows an earlier run's figure and says `last finished run`. A new run you cancel before the engine has reported its session ID isn't in the export, because there is no session to file it under.

## Long transcripts

The export file is never truncated: long answers and long action timelines are included in full. The file holds everything the transcript shows, including the full answers, so share it with the same care as the chat itself.

Untether caps an export file at 10 MB (Telegram allows 50 MB, but a large upload would hold up other messages from the bot while it sends). If the file is over that cap, or the upload fails, Untether sends the old inline preview instead: the first 3,000 characters of the transcript, with a note that the file couldn't be attached. A slow upload that times out after reaching Telegram can occasionally deliver both the file and the preview.

## Related

- [Commands & directives](../reference/commands-and-directives.md) — full command reference
- [Cost budgets](cost-budgets.md) — track and limit API costs
