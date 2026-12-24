---
paths:
  - "src/untether/telegram/**"
  - "src/untether/transport.py"
  - "src/untether/scheduler.py"
  - "src/untether/sdnotify.py"
  - "src/untether/service_manager.py"
  - "src/untether/settings.py"
---

# Telegram Transport Rules

## Outbox model

ALL Telegram writes (send, edit, delete) MUST go through `TelegramOutbox`. Never call Bot API methods directly from command handlers or bridge code.

- Sends: `transport.send(channel_id, message, options)`
- Edits: `transport.edit(ref, message)`
- Deletes: `transport.delete(ref)`

The outbox handles coalescing, priority scheduling, and rate limiting automatically.

## Callback data

- Max 64 bytes (Telegram enforced)
- Format: `prefix:action:id` (e.g. `claude_control:approve:req_123`)
- Must call `answerCallbackQuery` promptly to clear the button spinner

## Early callback answering

For time-sensitive callbacks (approval buttons), use early answering:
- Set `answer_early = True` on the callback backend
- Provide `early_answer_toast()` returning the toast text ("Approved", "Denied", etc.)
- Dispatch calls `answerCallbackQuery` before processing the action
- With `approval_originator_only` on (#388, default off, hot-reloads via `update_from`), `_dispatch_callback` refuses
  a `claude_control:` / `ia:` / `aq:` / `agy_plan:` tap from anyone but the run's originator **before** the early answer — the early toast
  reserves a control claim, so never move the check after it. Logic: `telegram/approval_originator.py`

## Ephemeral messages

Messages that should auto-delete when a run finishes:
- Register via `register_ephemeral_message(channel_id, anchor_msg_id, ref)` in `runner_bridge.py`
- `ProgressEdits.delete_ephemeral()` cleans them up on run completion

## Rate limiting

- Per-chat pacing: private 1.0 msg/s, groups 20/60 msg/s
- On 429: `RetryAfter` raised, op requeued unless superseded
- Non-429 errors: logged and dropped. One exception (#1207): a **final** whose `sendMessage` certainly failed (never
  sent, or HTTP 5xx) is kept in `pending_finals.json` (`telegram/pending_finals.py`, via the send's `on_failure`
  callback, which fires inside the outbox op even after its waiter is cancelled) and redelivered after the next good
  `getUpdates` or restart. Never keep a timeout or 4xx: it may already be in the chat, or fails the same way again.
  An op the outbox fails before dispatch (close, flush timeout, fatal worker) must go through `OutboxOp.drop()` so
  `on_dropped` keeps it (#1286); never `set_result(None)` such an op directly
- Error lines carry `kind` (#823): wrap the transport calls for an Untether surface in `with message_kind("…")`
  (`transport.py`). The outbox op captures the kind at enqueue and re-applies it on the worker, so set it around the
  `transport.*` call, not inside the outbox
- `send_message(replace_message_id=…)` queues the replaced message's delete with `wait=False` (#928) — a slow delete
  must never hold a final's delivery

## Message limits

- Telegram message limit: 4096 chars after entity parsing
- Untether splits long responses across multiple messages by default (~3500 chars per chunk)
- Trim mode (`message_overflow = "trim"`) truncates to a single message

## Inline keyboards

- `RenderedMessage.extra["reply_markup"]["inline_keyboard"]` for buttons
- Approval buttons: detect transitions via keyboard length changes
- Push notification: sent separately (`notify=True`) when approval buttons appear

## Outbox file delivery

Agents write files to their run's own folder, `.untether-outbox/run-<hash>/` (`run_outbox_subdir`, named in the preamble; #1594), during a run. On completion, `outbox_delivery.py` scans, validates (deny-glob, size limit, file count cap), sends as Telegram documents with `📎` captions, and cleans up. Configure via `[transports.telegram.files]`: `outbox_enabled`, `outbox_dir`, `outbox_max_files`, `outbox_cleanup`, `outbox_stale_policy`.

Freshness (#924): only entries changed since the dispatch's `outbox_since` are sent; older ones are quarantined to `.skipped/` once. Always thread `outbox_since` through every `handle_message` re-entry (a live session uses its spawn time, never a turn's), and read the outbox settings per delivery via `_load_outbox_settings(cfg)` — never `cfg.outbox_config` directly (frozen at startup, so edits wouldn't hot-reload).

## Progress persistence

`progress_persistence.py` tracks active progress messages in `active_progress.json`. On startup, orphan messages from a prior instance are edited to "⚠️ interrupted by restart" with keyboard removed, and an entry's tracked approval push (`notify_message_id`, set/cleared by `ProgressEdits._persist_approval_notify`) is deleted (#1084). Keep new entry keys optional: older files must still load.

## Telegram update_id persistence (#287)

`offset_persistence.py` persists the last confirmed Telegram `update_id` to `last_update_id.json` (sibling to config). On startup, `poll_updates` loads the saved offset and passes `offset=saved+1` to `getUpdates` so restarts don't drop or re-process updates within Telegram's 24h retention window. Writes are debounced (5s interval, 100-update cap) via `DebouncedOffsetWriter` — see its docstring for the crash/replay tradeoff. Flush happens automatically in the `poll_updates` finally block.

## TelegramBridgeConfig hot-reload (#286)

`TelegramBridgeConfig` is unfrozen (slots preserved). `update_from(settings)` applies a reloaded `TelegramTransportSettings` to the live config; `handle_reload()` in `loop.py` calls it and refreshes the two cached copies in `TelegramLoopState`. `route_update()` reads `cfg.allowed_user_ids` live so allowlist changes take effect on the next message. Restart-only keys (`bot_token`, `chat_id`, `session_mode`, `topics`, `message_overflow`) still warn with `restart_required=true`. Every restart notice gets its "how to apply" text from `service_manager.restart_hint()` (#927) — never hardcode a systemd unit or launchd label.

## sd_notify (#287)

`untether.sdnotify.notify(message)` sends `READY=1`/`STOPPING=1` to systemd's notify socket (stdlib only — no dependency). `NOTIFY_SOCKET` absent → no-op False. `poll_updates` sends `READY=1` after `_send_startup` succeeds; `_drain_and_exit` sends `STOPPING=1` at drain start. Requires `Type=notify` + `NotifyAccess=main` in the systemd unit (see `contrib/untether.service`).

## /at command (#288)

`telegram/at_scheduler.py` is a module-level holder for the task group + `run_job` closure; `install()` is called from `run_main_loop` once both are available. `AtCommand.handle` calls `schedule_delayed_run(chat_id, thread_id, delay_s, prompt)` which starts an anyio task that sleeps then dispatches. Pending delays tracked in `_PENDING`; `/cancel` drops them via `cancel_pending_for_chat(chat_id, thread_filter=…)`. Drain integration via `at_scheduler.active_count()`. No persistence — restart cancels all pending delays (documented in issue body).

`/at` freezes the engine and context a plain prompt in that chat/topic would use (#950): `CommandContext.default_engine_override`
(topic/chat `/agent` default) and `ambient_context` (topic/chat `/ctx` binding), both filled by `dispatch_command`, then the
project → global defaults. Never call `resolve_engine(engine_override=None, …)` for a run a command starts — that skips
the topic/chat `/agent` default and can fire on a different engine than a plain message would.

## Markdown rendering (`telegram/render.py`)

`render_markdown()` rewrites markdown-it `text` tokens only — never code spans or code blocks. A bare `<br>` / `<br/>` / `<br />` becomes a line break (a space in a table row); every other tag stays escaped text (#786, keeps #713's posture). Bare filenames ending `.md` / `.sh` / `.py` become inline code so neither linkify nor Telegram clients auto-link them as domains (#788); explicit link text and real URLs are left alone. Closing `*`/`_` emphasis markers never end up inside a bare URL's link (#1152, `_linkify_inline` replaces markdown-it's inline linkify rule). A GFM pipe table (a `|` line followed by a `|---|` delimiter row) keeps one row per line: row breaks become hardbreaks, the delimiter row is dropped and the header row is bolded; `split_markdown_body()` repeats the header when a table is split across chunks (#797). Single newlines in line-structured text are kept as line breaks while wrapped prose reflows (#870); an ordered list keeps its own start number (#886, sulguk ignores `<ol start>`, so it goes on the first `<li value>`), and a loose list item's first paragraph is unwrapped so its text stays on the marker's line (#1094).

## Forward-coalesce command barrier (#807)

A slash command sent while a prompt is pending in the `ForwardCoalescer` window
(`telegram/loop.py`, `_apply_command_barrier`) is a barrier:

- `/cancel`, `/new`, `/continue` → `ForwardCoalescer.drop(key, reason=<cmd>)`
  (INFO `forward.prompt.dropped`) and a reply to the dropped prompt:
  `🗑️ Dropped N message(s) sent just before /<cmd> — …`. Never drop silently (#794).
  For `/cancel` that notice is its reply: `handle_cancel(dropped_pending=True)` skips only
  the bare "nothing running" fallbacks — idle close / `/at` / loop replies still go (#1084).
- any other command → `ForwardCoalescer.flush(key, reason="command")` first.
  **Best-effort ordering only:** the prompt is dispatched via `start_soon` and
  awaits prefs/context, so a `/model` or `/planmode` right behind it can still
  apply to it. Don't document or test it as a strict guarantee.
- `/<engine>` / `/<project>` directives and `/steer <text>` are prompts — they
  skip the barrier and meet the #794 merge/flush rules.

## Reply and quote context (#736)

The replied-to message (or the user's selected quote, which wins) is appended to the prompt by
`append_reply_context()` (`telegram/reply_context.py`) **after** directive, engine and resume parsing, as escaped,
bounded (`REPLY_CONTEXT_MAX_CHARS`) reference data inside `<telegram_reply_context>`. Resume-footer routing lines are
removed first (`strip_reply_routing_lines`). Never let reply or quote text reach the routing parsers.
Only a reply to this bot's own message (`reply_is_from_self`, matched by bot id, never username) may route a run's project,
branch or resume session (#1583); any other author's text is reference data only. A `/cmd@other_bot` is dropped in
groups before dispatch (#1590).

## Plan outline rendering

Plan outlines render as formatted Telegram text via `render_markdown()` + `split_markdown_body()`. Approval buttons (✅/❌/📋) appear on the last outline message. Outline and notification messages are cleaned up on approve/deny via `_OUTLINE_REGISTRY`.

## /new command

`/new` cancels the running tasks (and pending `/loop` entries) of the message's thread in forum supergroups and private chats — chat-wide in non-forum groups — via `_cancel_chat_tasks(..., thread_filter=thread_filter_for(msg))` (in `commands/topics.py`; the predicate lives in `telegram/topics.py`, General = no thread = topic id 1) before clearing stored sessions ([#826](https://github.com/littlebearapps/untether/issues/826)). The `/cancel` no-reply fallback uses the same predicate for running tasks, queued jobs, `/at` delays and loops. Scope key = `RunningTask.thread_id` (the originating message's thread), never the echoed `ref.thread_id`. This prevents process leaks from orphaned Claude/engine subprocesses.

An idle Claude live session (answered, no in-flight turn or background task; `running_task_is_idle_after_result`) is
not a "running" task for wording or ambiguity: `/new` says `closed the idle session` (#895), and `/cancel` closes it
(`cancel.idle_session_closed`) and **carries on** to drop pending `/at` delays and loops, always replying (#902).
Never return early from `/cancel` after closing an idle session. The same holds for any engine's run whose final is out
while its process is still torn down (`running_task_is_delivered_teardown`, #1176).

A message sent while a chat's first run hasn't reported its session yet waits on that run (`telegram/first_start.py`,
#1157) and has no queued card, so the job-queue cancel paths never see it. Every way `/cancel` or `/new` stops a
starting run must also call `first_start.drop_waiting(...)` (each woken waiter then replies with the #807-style dropped
notice) — never let a waiter start a fresh conversation nobody saw queued. Likewise a prompt still in its arrival line
(`telegram/arrival_order.py`, #1164: it waits behind an earlier prompt that is sending its notice or queued card) has
neither a card nor a first-start wait: `/new` always calls `arrival_order.drop_waiting(...)` too, and so does a
`/cancel` that stops a run which hasn't reported its session (the same condition as `first_start.drop_waiting`); the
dropped prompt replies with the same notice when its turn comes. A `/cancel` of a run that has its session leaves
in-line prompts to queue and run, like its queued follow-ups.

`/new` also empties the `ThreadScheduler` queue for its scope (`drop_for_new`, #1717) and closes each queued card with
the dropped notice. A message on its way into the queue, or a job taken off it that isn't a running task yet (cwd
lookup, session hand-off, a recovery re-entry), is in neither place: it carries a `scheduler.reset_guard(...)` taken
before its first await, checked in `run_job`, right before `handle_message` registers the run (`may_start`) and before
the session is saved. Any new path that starts a run on a stored session must pass that guard on. In the `/new`
handlers, clear the stored session **before** any Telegram edit.

## After changes

If this change will be released, run integration tests T1-T10 (Telegram transport), S7 (rapid-fire), S8 (long prompt) via `@untether_dev_bot`. See `docs/reference/integration-testing.md` — the "Changed area" table maps `telegram/*.py` changes to required tests.

**NEVER use `@hetz_lba1_bot` (staging) for initial dev testing. ALWAYS use `@untether_dev_bot` first.** Stage rc versions on `@hetz_lba1_bot` only after dev integration tests pass.
