# Codex -> Untether event mapping

This document describes how Codex exec --json events are translated to Untether's normalised event model. The opt-in app-server transport (#962) is mapped in [its own section](#app-server-transport-962) at the end.

> **Authoritative source:** The schema definitions are in `src/untether/schemas/codex.py` and the translation logic is in `src/untether/runners/codex.py`. When in doubt, refer to the code.

## Invocation

On exec, Untether runs Codex non-interactively: it never stops to ask for approval, and has no plan mode, questions, live sessions or steer. The app-server transport has all of them (see [runner.md](runner.md)). The argv (prompt on stdin) is:

```text
codex [extra_args] [--profile <p>] [--model=<m>] [-c model_reasoning_effort=<level>] \
  [-c web_search="live"|"disabled"] exec --json --skip-git-repo-check --color=never [--sandbox read-only -c approval_policy="never"] \
  [--cd=<folder> resume <thread_id> | --cd=<folder> resume --last] -
```

* **`extra_args`** default to `["-c", "notify=[]"]` and sit at the root, before `exec`. A deny-list rejects managed flags (`--json`, `--skip-git-repo-check`, `--color`, `--output-schema`, `--output-last-message`, `--ask-for-approval`/`-a`, exec-only `--ignore-rules`/`--ignore-user-config`), bypass flags (`--yolo`, `--dangerously-bypass-approvals-and-sandbox`, `--approve-for-me`, `--not-so-yolo`, `--dangerously-bypass-hook-trust`, `--sandbox danger-full-access`, `-c` values mentioning `danger-full-access`, `:danger`, `bypass` or `dangerously`, checked both as written and TOML-decoded, so `\uXXXX` escapes and quoted keys don't hide them, [#1602](https://github.com/littlebearapps/untether/issues/1602)), workspace flags (`--cd`/`-C`, `--worktree`, exec-level `--trust` from codex-cli 0.169.0, which would save project trust for future chats, [#1040](https://github.com/littlebearapps/untether/issues/1040), and `--remote` / `--remote-auth-token-env`, which from codex-cli 0.171.0 run the turn on another app server outside Untether's permission modes, [#1394](https://github.com/littlebearapps/untether/issues/1394)) and a bare `--`, in every spelling. A blocked flag stops the Codex engine loading, and the error names the flag ([#209](https://github.com/littlebearapps/untether/issues/209), see [Engine CLI flags](../../../how-to/security.md#engine-cli-flags-extra_args)). Root `--sandbox read-only|workspace-write` stays allowed.
* **Approval policy** (`/config` → Approval policy): **full auto** (default) adds no sandbox flag, so Codex uses its own sandbox setting. **safe** adds `--sandbox read-only` and `-c approval_policy="never"` at the `exec` level (before `resume`, which has no `--sandbox`; also used for a resume in an untrusted folder, below), so they outrank root-level flags, a profile and `config.toml`. The policy matters because a resumed session keeps the reviewer it was started with, and Codex's own reviewer could otherwise let a command out of the read-only sandbox. Untether never passes `--ask-for-approval`: `codex exec` ignores it ([#830](https://github.com/littlebearapps/untether/issues/830)). Any other `permission_mode` value logs `codex.permission_mode.unknown` once per value and runs full auto, except on a webhook run, which runs safe instead and logs `codex.webhook_unknown_mode_safe` ([#1142](https://github.com/littlebearapps/untether/issues/1142)).
* **Folder of a resumed run** ([#1866](https://github.com/littlebearapps/untether/issues/1866), checked on codex-cli 0.179.0, 2026-12-27): `codex exec resume <thread_id>` works in the folder saved with the thread, not in the one it is started in. Every resume and `/continue` therefore passes `--cd=<the run's folder>` at the `exec` level (`resume` has no `--cd`). The thread stays there on later resumes. `resume --last` picks the newest thread whose folder is the `--cd` one, which is the choice it made without the flag, or starts a new thread when there is none. Project trust and `.codex/config.toml` are read for the new folder, but the thread keeps its saved sandbox and reasoning level. So in a folder Codex doesn't trust, or whose trust can't be read, a resume also gets the same two flags, and a ⚠️ row says so, unless your Codex config or `extra_args` allow writing. The thread then stays read-only until `/new`. A fresh run needs neither flag.
* **Model and resume id** are validated before spawn (no leading dash, no control characters; `runner.argv.invalid_value`). The model is joined to its flag; the thread id is positional in `exec resume`, where clap (0.160.1) reads a dash-leading token as an option, so validation is the whole defence there ([#1034](https://github.com/littlebearapps/untether/issues/1034)). With no chat override, a resumed run gets `--model=<Codex's configured model>`, read before the spawn when it isn't cached (at most 4 s, and not when the pre-spawn guard refuses the run), so the thread doesn't keep a cleared model. If the read fails or takes longer, no model is passed, the thread keeps its saved one and `/new` starts fresh ([#1747](https://github.com/littlebearapps/untether/issues/1747)).
* **Resume value = thread UUID only** ([#1065](https://github.com/littlebearapps/untether/issues/1065), checked on codex-cli 0.162.1, 2026-10-13). `codex exec resume [SESSION_ID]` natively takes a thread id **or a thread name**, but an unknown name (or any other non-UUID value, such as a URL) silently starts a **new** thread instead of failing, while an unknown UUID fails cleanly (`no rollout found for thread id …`). Untether keys sessions on the `thread.started` UUID, so a name never resumed under Untether anyway (the run failed the "emitted session id … but expected …" check after the new thread was created). `CodexRunner.check_resume_value` therefore refuses anything but a UUID before spawning. Native gap recorded here: thread names are not available on Untether's surface; revisit if Codex adds a strict lookup (fail when the name is unknown) or reports the name with the thread id.
* **Reasoning** (`/config` → Reasoning): the levels the model lists in Codex's `model/list` (`low` … `max`, and `ultra` / `persistent` where listed, [#1664](https://github.com/littlebearapps/untether/issues/1664), [#846](https://github.com/littlebearapps/untether/issues/846)), passed as `-c model_reasoning_effort=<level>`; the usual four when the catalogue can't be read or doesn't list the model. `/reasoning` and the buttons share that list, so no other level can be set ([#1700](https://github.com/littlebearapps/untether/issues/1700)). `minimal` is not offered ([#416](https://github.com/littlebearapps/untether/issues/416)).
* **Web search** (`/config` → Web search, [#423](https://github.com/littlebearapps/untether/issues/423)): Live adds `-c web_search="live"`, Off `-c web_search="disabled"`, after `extra_args` so it wins over an operator's own `-c web_search`; Codex default adds nothing.
* **Exit code 2** with a clap argv error on stderr (`error: unexpected argument …` and similar) also logs `codex.argv.rejected` with the argv, to flag upstream flag drift.

## The 3-event Untether schema

The Untether event model uses 3 event types. The `action` event includes a `phase` field to represent started/updated/completed lifecycles.

### 1) `started`

Emitted **as soon as the resume token is known** (Codex: `thread.started.thread_id`).

```json
{
  "type": "started",
  "engine": "codex",
  "resume": { "engine": "codex", "value": "0199..." },
  "title": "Codex",               // optional
  "meta": { "model": "o3", "permissionMode": "safe" }  // optional: used for 🏷 footer
}
```

Note: Codex JSONL does not include model or permission info in its event stream. The runner populates `meta.model` from the `/config` model override, else the model Codex's own config resolves to from a cached zero-token app-server read (`runners/codex_reads.py`; a later supplementary `started` carries it when that read lands mid-run), else leaves it out — never a guessed name ([#1360](https://github.com/littlebearapps/untether/issues/1360)). On a resumed run it names only a model that was passed ([#1747](https://github.com/littlebearapps/untether/issues/1747)). `meta.effort` is set when a reasoning level is set, and `meta.permissionMode` only when the approval policy is `safe` (non-default). See [Invocation](#invocation) for what each setting does to argv.

### 2) `action`

Emitted for **everything that is progress / updates / warnings / per-item lifecycle**.

```json
{
  "type": "action",
  "engine": "codex",
  "action": {
    "id": "item_5",
    "kind": "tool",               // command | tool | file_change | web_search | subagent | note | turn | warning | telemetry
    "title": "docs.search",       // short label for renderer
    "detail": { ... }             // structured payload (freeform)
  },
  "phase": "started",             // started | updated | completed
  "ok": true,                     // optional; present when phase=completed (or warnings)
  "message": "optional text",     // optional; logs/warnings can use this
  "level": "info"                 // optional: debug|info|warning|error
}
```

### 3) `completed`

Emitted once at end-of-run with the **final answer** (from `agent_message`) and final status.

```json
{
  "type": "completed",
  "engine": "codex",
  "resume": { "engine": "codex", "value": "0199..." },  // if known
  "ok": true,
  "answer": "Done. I updated the docs...",
  "error": null,
  "usage": { "input_tokens": 24763, "cached_input_tokens": 24448, "cache_write_input_tokens": 0,
             "output_tokens": 122, "reasoning_output_tokens": 64 }  // optional; THREAD running total
}
```

The runner forwards all five fields of `turn.completed.usage` as the thread's running total: unchanged for the process's first turn, summed over its turns for a goal's later ones ([#1746](https://github.com/littlebearapps/untether/issues/1746)). The bridge then rewrites the five flat fields to **this run's delta** using the per-thread ledger in `session_costs.json`, and adds `thread_total_usage` (the running total) and `token_delta_source` ([#419](https://github.com/littlebearapps/untether/issues/419); details in the [cheatsheet](exec-json-cheatsheet.md)). `/usage` in a Codex chat shows Codex's plan quota (both transports, [#966](https://github.com/littlebearapps/untether/issues/966)), then the token totals of the chat's last Codex session, with cached input and reasoning output shown as subsets ([#417](https://github.com/littlebearapps/untether/issues/417)).

How the three events are used:

* `started` carries the resume token. The runner takes that thread's session lock before it passes the event on, so runs on one thread never overlap.
* `action` carries every step, note and warning, with `phase` for its lifecycle.
* `completed` carries the final status, the answer (from Codex's `agent_message` items) and the usage.

---

## How everything fits together (end-to-end)

From the bridge/runner point of view:

1. **Bridge receives Telegram prompt**
2. Bridge tries to extract a resume line (`codex resume <uuid>`) from the message/reply (runner-owned parsing). 
3. Bridge calls `runner.run(prompt, resumeTokenOrNone)`
4. Codex runner spawns `codex exec --json ...` and reads JSONL line-by-line. 
5. The *first moment the runner can know thread identity* is:

   * `thread.started` → contains `thread_id` (the resume value)
6. Runner must (per Untether’s concurrency invariant) **acquire the per-thread lock as soon as the new thread token is known**, before emitting `started`. 
7. Runner translates subsequent Codex JSONL lines into `action` events for progress rendering.
8. Runner captures the final answer from `item.completed` where `item.type="agent_message"`. 
9. Runner emits exactly one `completed` event, on the first `turn.completed` or failure, including the captured final answer. It reads on until Codex exits: while a goal is active Codex starts more turns, and each is a `TurnEvent` segment delivered as its own message ([#1746](https://github.com/littlebearapps/untether/issues/1746)).

---

## Direct translation: every Codex `exec --json` line → the 3-event schema

Codex emits two categories: **top-level lines** and **item lines**. 

### A) Top-level lines

#### `thread.started`

Codex:

```json
{"type":"thread.started","thread_id":"0199..."}
```

→ Untether:

* emit **`started`**:

  * `resume.value = thread_id`

On a new thread this is the first line that names it. On a resumed run the id must match the one Untether asked for; a different id ends the run with an error.

---

#### `turn.started`

Codex:

```json
{"type":"turn.started"}
```

→ Untether:

* emit **`action`** with a synthetic action id, `turn_<n>`, counted from `turn_0` within the run

  * `kind="turn"`, `phase="started"`, `title="turn started"`

It also clears the answer stored for the previous turn.

---

#### `turn.completed`

Codex includes usage:

```json
{"type":"turn.completed","usage":{...}}
```

→ Untether:

* emit **`completed`**

  * `ok=true`
  * `answer = last seen agent_message text` (or `""` if none)
  * `usage = usage` (optional)

This line is what marks the run as succeeded.

While a goal is active, Codex starts another turn in the same process ([#1746](https://github.com/littlebearapps/untether/issues/1746)). From then on `turn.started` → `TurnEvent(started, reason="unknown")`, the turn's items → `action` as usual, and `turn.completed` / `turn.failed` (or the process exiting mid-turn) → `TurnEvent(completed)`. Lines between turns are dropped. The runner reads up to 16 MB ahead of a slow Telegram send, then lets Codex's writes block. A `/cancel` during such a send stops Codex at once, even if the next turn's lines haven't been handled yet.

---

#### `turn.failed`

Codex:

```json
{"type":"turn.failed","error":{"message":"..."}}
```

→ Untether:

* emit **`completed`**

  * `ok=false`
  * `error = error.message`
  * `answer = last seen agent_message` (if any; usually empty)

This is “run ended, but failed”. 

---

#### Top-level `error` (stream error)

Codex:

```json
{"type":"error","message":"stream error: broken pipe"}
```

Cheatsheet meaning: this is a **fatal stream failure** (not just a tool failure).
However, Codex may also emit transient reconnect notices as `type="error"` with
messages like `"Reconnecting... 1/5"` while it retries a dropped stream. Treat
those as non-fatal progress updates (do **not** end the run).

→ Untether (does **not** end the run on its own):

* `Reconnecting... N/M` → **`action`** with id `codex.reconnect`, `kind="note"`, `level="info"`, `detail={ attempt, max }`; `phase="started"` for attempt 1, `"updated"` after, so the row updates in place
* any other message → a warning **`action`** (`kind="warning"`, `phase="completed"`, `ok=false`, `level="warning"`, `message=message`)

The run ends via `turn.completed` / `turn.failed`, or when the process exits: a non-zero exit code emits a warning plus `completed` with `ok=false` (`codex exec failed (rc=…)` with a stderr excerpt); a clean exit with no `turn.*` emits `completed` with `ok=true` and the captured answer, or `ok=false` if no `thread_id` was ever seen.

---

### B) Item lines: `item.started`, `item.updated`, `item.completed`

All item lines include `item.id`, which stays the same from `item.started` to `item.completed`, so it is used
unchanged as `action.action.id`.

#### General rule (for any item.* line)

* `action.action.id = item.id`
* `action.phase = started | updated | completed`
* `action.action.kind` derived from `item.type`
* `action.action.detail` contains the relevant item fields (possibly trimmed)

Now, map each `item.type`:

---

## Item-type mapping: `item.type` → `action.kind/title/detail/ok`

Below is a “complete coverage” mapping for all item types listed in the cheatsheet. 

### 1) `agent_message`

Codex:

```json
{"type":"item.completed","item":{"id":"item_3","type":"agent_message","text":"...","phase":"final_answer"}}
```

`item.phase` is optional (`commentary`, `final_answer`, or absent).

→ Untether:

* `phase="commentary"` → **`action`** with `kind="note"`, `title=item.text`, `detail={ phase: "commentary" }` on started/updated/completed (`ok=true` on completion)
* any other `agent_message`: **no `action`**; on `item.completed` the text is stored for the turn
* the final answer is the turn's last `final_answer` message, else its last message with no phase; it is delivered by the eventual `completed` event (a new `turn.started` resets it)

---

### 2) `reasoning` (usually only `item.completed`, if enabled)

Codex gives a text breadcrumb. 

→ Untether `action`:

* `kind="note"`
* `title=item.text`
* `phase` maps 1:1 to started/updated/completed; `ok=true` on completion

---

### 3) `command_execution` (`item.started` and `item.completed`)

Codex fields include `command`, `status`, `aggregated_output` (often noisy), and
`exit_code` (null or omitted until completion). 

→ Untether `action`:

* `kind="command"`
* `title=item.command` with the run directory prefix stripped from paths
* `phase` maps 1:1 to started/updated/completed
* on completion: `detail={ exit_code, status }` and `ok = (item.status == "completed")` (and `exit_code == 0` when it is an int); `aggregated_output` is never copied

Note: “failed” command becomes `ok=false` but it’s still just an `action` completion — the overall run might still succeed later, depending on agent behaviour.

---

### 4) `file_change` (only `item.completed`)

Codex contains `changes[]` and `status`. 

→ Untether `action`:

* `kind="file_change"`
* `title` = the changed paths joined with `, ` (or `N files` when none carry a path)
* `detail={ changes: [{ path, kind }], status, error: null }`
* `phase="completed"` (started/updated lines are ignored)
* `ok = (item.status == "completed")`

---

### 5) `mcp_tool_call` (`item.started` and `item.completed`)

Codex contains server/tool/arguments/status and may include result/error on
completion. Result can be large; may include base64 in content blocks. 

→ Untether `action`:

* `kind="tool"`
* `title=f"{item.server}.{item.tool}"`
* `detail={ server, tool, arguments, status }`
* on completion, include *summary* of result:

  * e.g. `detail.result_summary = { content_blocks: N, has_structured: bool }`
  * include `detail.error_message` if failed
* `phase` maps 1:1 to started/updated/completed
* `ok = (item.status == "completed" and item.error is None)`

Full `result.content` is never copied into `detail` (it can hold large base64 blobs); only the summary is kept.

---

### 6) `web_search` (`item.started` and `item.completed`)

Codex includes `query` (empty on `item.started`), an untyped `action`
(`{"type": "search"|"open_page"|"find_in_page"|"other", …}`) and, on
completion, opaque `results`. The schema keeps `action`/`results` as `Any` so an
unknown future action type never drops the line (#419).

→ Untether `action` (same raw id on both phases, so the started row completes in place):

* `kind="web_search"`
* `phase="started"` / `"completed"`, `ok=true` on completion
* `title` from `runners/codex.py:_web_search_title()`:

  | `action.type` | title | `detail.action_type` | rendered prefix |
  |---|---|---|---|
  | `search` | `action.query` → `query` → first 3 `queries` joined with ` · ` (+ ` (+N more)`) | `search` | `searched: ` |
  | `search` with no query at all | `web search` | `other` | none |
  | `open_page` | `action.url` → `query` → `page` | `open_page` | `opened: ` |
  | `find_in_page` | `"<pattern>" in <url>`, `"<pattern>"`, or `url` → `query` → `page` | `find_in_page` | `find in page: ` |
  | `other` / absent / unknown, `query` non-empty | `query` | `search` | `searched: ` |
  | `other` / absent / unknown, no `query` | `web search` | `other` | none |

* `detail={ query, action_type, url?, result_count? }` — raw `results` are never
  copied (only their count).
* Claude's `WebSearch` sets no `action_type` and keeps the `searched: ` prefix.

---

### 7) `todo_list` (`item.started`, `item.updated`, `item.completed`)

Codex includes checklist items with `completed` booleans. 

→ Untether `action`:

* `kind="note"`
* `title="todo <done>/<total>: <first unfinished item>"` (`…: done` when all are complete; `todo` when the list is empty)
* `detail={ done, total }`
* `phase` maps 1:1 to started/updated/completed
* `ok=true` when phase completed

This is the one item type where `item.updated` is common; each update edits the same row.

---

### 8) Item `error` (non-fatal warning as an item; only `item.completed`)

Codex:

```json
{"type":"item.completed","item":{"id":"item_9","type":"error","message":"command output truncated"}}
```

Cheatsheet: this is a **non-fatal warning** (different from top-level fatal `error`). 

→ Untether `action`:

* `kind="warning"`
* `title="⚠️ " + item.message`, `detail={ message }`, `message=item.message`, where `item.message` has its paths sanitised first: a path under the home folder becomes `~/…`, one inside the project becomes relative, any other absolute path `[path]`, and URLs `[url]` ([#1066](https://github.com/littlebearapps/untether/issues/1066))
* `level="warning"`
* `phase="completed"` (started/updated lines are ignored)
* `ok=true`: the progress row shows the ⚠️ as its status, not ✗; it does not end the run ([#987](https://github.com/littlebearapps/untether/issues/987))
* a repeat of a message already shown in the run is dropped: Codex 0.160 emits each config warning (e.g. an ignored `[project]` table in `~/.codex/config.toml`) twice, under two item ids

---

### 9) `collab_tool_call` and unknown item types

`collab_tool_call` (sub-agent coordination) decodes but emits **no action**. An `item.*` line whose `item.type` Untether doesn't know decodes as `unknown_item` (instead of being dropped as invalid JSONL) and also emits nothing.

---

## Translator logic (simplified pseudocode)

The translation is a single pass over the stream:

```python
final_answer = None
resume = None
did_emit_started = False
did_emit_completed = False
turn_index = 0

def emit(evt): yield evt  # emit to the output event stream

for line in codex_jsonl_stream:
    t = line["type"]

    if t == "thread.started":
        resume = {"engine": "codex", "value": line["thread_id"]}
        # acquire per-thread lock here (for new sessions) before emitting started
        emit({"type":"started","engine":"codex","resume":resume,"title":"Codex"})
        did_emit_started = True
        continue

    if t == "turn.started":
        emit({"type":"action","engine":"codex",
              "action":{"id":f"turn_{turn_index}","kind":"turn","title":"turn started","detail":{}},
              "phase":"started"})
        turn_index += 1
        final_answer = None
        continue

    if t == "item.started" or t == "item.updated" or t == "item.completed":
        item = line["item"]
        item_type = item["type"]
        item_id = item["id"]

        if t == "item.completed" and item_type == "agent_message" and item.get("phase") != "commentary":
            # simplified: a `final_answer` message wins over a later one with no phase
            final_answer = item.get("text","")
            continue

        # map item_type -> kind/title/detail/ok
        action_evt = map_item_to_action(item, phase=t.split(".")[1])
        emit(action_evt)
        continue

    if t == "turn.completed":
        emit({"type":"completed","engine":"codex","resume":resume,
              "ok":True,"answer":final_answer or "",
              "error":None,"usage":line.get("usage")})
        did_emit_completed = True
        continue

    if t == "turn.failed":
        emit({"type":"completed","engine":"codex","resume":resume,
              "ok":False,"answer":final_answer or "",
              "error":line["error"]["message"]})
        did_emit_completed = True
        continue

    if t == "error":  # stream error: progress/warning only, never ends the run
        emit(reconnect_note_or_warning(line.get("message")))
        continue

# If the stream ends without turn.completed/failed: rc != 0 -> completed ok=False;
# rc == 0 -> completed ok=True with final_answer (ok=False if no thread_id was seen)
```

This design preserves the Untether ordering/serialisation principles: `started` happens as soon as resume token is known, actions stream in order, and exactly one `completed` closes the run. 

---

## When `completed` is emitted

The answer text arrives in `agent_message`, but `completed` is emitted at the **turn boundary** (`turn.completed` / `turn.failed`), because:

* only `turn.completed` carries the usage,
* items can still follow an `agent_message`, and after `completed` only a goal's `TurnEvent` segments may come.

---

## App-server transport ([#962](https://github.com/littlebearapps/untether/issues/962))

With `transport = "app-server"` under `[codex]`, the same engine id runs `codex app-server --listen stdio://` and
reads JSON-RPC notifications instead of `exec --json` lines (checked on codex-cli 0.170.0). Every item is mapped to
the exec item it corresponds to and rendered by the exec translation, so the rows, titles and `ok` values are the
same on both transports. Transport choice, permissions and the native-vs-custom register: [runner.md](runner.md).

Handshake: `initialize` (`experimentalApi: false`, or `true` for plan mode, #965; deltas opted out) → `config/read` (Full auto only, for the trust
check) → `thread/start`, `thread/resume` or `thread/list` (`/continue`) → `turn/start {threadId, input, effort?,
turnTrigger: "untether"}`. An attended run then stays open for follow-ups
([live sessions](runner.md#live-sessions-steer-and-compact-964)); on a cron or webhook run, or with
`[watchdog] live_sessions = false`, stdin closes after `turn/completed` and Codex exits by itself.

| App-server message | Untether |
|---|---|
| `thread/start` / `thread/resume` result | `started`; `meta.model` is the result's `model` (the real model in the footer) |
| `item/started`, `item/completed` | `action` started/completed, via exec's item translation: `commandExecution` (`inProgress` → `in_progress`), `fileChange` (`kind {type}` → `kind`; completed only, like exec), `mcpToolCall` (`structuredContent`), `webSearch` (`openPage`/`findInPage` → exec's names), `reasoning` (summary text; completed only), `agentMessage` with `phase: "commentary"` (note row) |
| `collabAgentToolCall`, `imageView` | a `subagent` / `tool` row (exec has no such items) |
| `subAgentActivity` (codex-cli 0.172, [#1448](https://github.com/littlebearapps/untether/issues/1448)) | a `subagent` row `<verb> <name>` (shown as `subagent: started explorer`): `kind` `started` / `interacted` → messaged / `interrupted` (failed row) / `completed` → finished; the name is the last segment of `agentPath` |
| any other item type | a generic `tool` row titled with the type; `codex.app_server.unknown_item` logged once per type. `userMessage`, `hookPrompt` and `plan` get no row |
| `contextCompaction` | a `note` row: `🗜️ Compacting context…` on `item/started`, `🗜️ Context compacted` on `item/completed` (Claude's wording); `usage.compaction = {count, trigger: "auto"}` → `runner.completed compactions=N` (#832) |
| `thread/tokenUsage/updated` | a `telemetry` action (`context_pct`, `context_used`, `context_window`, `model`) from `last.totalTokens / modelContextWindow`, only when (pct, window) changes and never without a window; the header's `N% ctx`. `total` is kept for the final's usage |
| `agentMessage` | the answer: the last `phase: "final_answer"`, else the last unnamed message, else the last message. `moderation.moderated` logs `codex.app_server.moderated mode=…` once per run; the text is shown as sent |
| `turn/completed` `completed` | `completed` ok; `usage` carries exec's five token keys from the last update's `total` (thread-cumulative, as exec's `turn.completed.usage`), `context {pct, used, window, model}` and `compaction` when there was one |
| `turn/completed` `failed` / `interrupted` | every row still open is closed (`ok: false`, `detail.status` `failed` / `cancelled`; Codex never completes them, Δ D19), then `completed` error with the turn's message and any answer so far. `usage.codex_error_info` carries `TurnError.codexErrorInfo` (an object variant by its key), which picks the hint (`error_hints.CODEX_ERROR_INFO_HINTS`) |
| `error` `willRetry: true` | exec's reconnect row (`codex.reconnect`, started then updated) |
| `error` `willRetry: false` | a failed note, as exec shows its `error` line |
| `warning`, `configWarning`, `deprecationNotice` | one ⚠️ row per message per run (#987), paths and URLs masked (#1066, #1151); `deprecationNotice` also logs `codex.app_server.deprecation`. The untrusted-project `configWarning` gives exec's #1240 row and footer instead |
| `item/commandExecution\|fileChange\|permissions/requestApproval` ([#963](https://github.com/littlebearapps/untether/issues/963)) | an approval card: `action` started, `kind: warning`, `detail {request_id, request_type, inline_keyboard, line_breaks}`; logs `codex.app_server.approval`. A tap writes Codex's decision (`codex.app_server.approval.answered action=… decision=…`) |
| `serverRequest/resolved` | closes the card (`action` completed, same id) with the answer (`✅ Approved: …`, `🔁 Allowed for session`, `📌 Always allowed`, `❌ Denied`, `🛑 Stopped`) or `⏹️ Withdrawn by Codex` when nobody answered (`codex.app_server.approval.withdrawn`), `⏹️ Cancelled` when that was because Untether interrupted the turn (`/cancel`, `/new`, time limit; `cancelled=true`, [#1689](https://github.com/littlebearapps/untether/issues/1689)); cards still open at `turn/completed` are closed the same way |
| `item/fileChange/patchUpdated` | refreshes the cached diff for that item's card (no row) |
| `item/autoApprovalReview/started` / `completed` | a 🛡️ `note` row: `🛡️ Auto-review: <action>…`, then allowed / denied (`ok: false`, `level: warning`, with the rationale) / timed out / stopped; `codex.app_server.auto_review` logged. Payload read as a dict (`[UNSTABLE]`) |
| `guardianWarning` | a ⚠️ row like `warning` |
| approval request in a cron or webhook run | declined by the peer; one 🔒 row per run, `permission.unattended_deny` per request, `usage.unattended {trigger, mode, denied}` for the footer |
| `item/tool/requestUserInput` ([#965](https://github.com/littlebearapps/untether/issues/965), Plan mode only) | attended with Ask mode on: a question card on the shared ask keyboard (`codex.app_server.question`), answered as `{answers: {<id>: {answers: [..]}}}`; its `serverRequest/resolved` closes the row `❓ answered` (`(hidden)` for `isSecret`) or withdraws it. Cron/webhook runs and Ask mode off: the peer answers `{answers: {}}` (🔒 row / ❓ note) |
| `plan` item, `turn/plan/updated`, `thread/settings/updated` (#965) | the completed `plan` text is a plan turn's final (and its plan card); a `📋 Plan` checklist row; `collaborationMode.mode` only (`codex.app_server.thread_settings`). See [runner.md](runner.md#plan-mode-and-questions-965) |
| any other server request (MCP elicitation, …) | declined by the peer, plus one ⚠️ row per request |
| `account/rateLimits/updated` | merged into the quota cache (`runners/codex_reads.merge_push`; sparse, null never clears): the final's quota footer and a cap-hit's `usage.codex_resets_at` ("It resets in …" on the `usageLimitExceeded` hint) ([#966](https://github.com/littlebearapps/untether/issues/966)) |
| `model/rerouted` (this thread) | a supplementary `started` with `meta.model = toModel`, so the footer names the model that ran; logs `codex.app_server.model_rerouted` ([#846](https://github.com/littlebearapps/untether/issues/846)) |

Rows raised before the thread exists (a `configWarning` right after `initialize`) wait until `started` has gone out.
Items, errors, usage updates and turns of another thread (a sub-agent's) are ignored, except that a sub-agent's
`fileChange` item is cached for its approval card, which says "(sub-agent)". A notification Untether
doesn't read is logged once per method at debug (`codex.app_server.notification_ignored`).
