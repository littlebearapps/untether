Below is a concrete implementation spec for the **Anthropic Claude Code (“claude” CLI / Agent SDK runtime)** runner, first shipped in Untether v0.3.0 and kept current with the code. The "Code changes", "Test plan" and checklist sections further down are the original v0.3.0 spec; where they differ from the sections above, the code and the sections above win.

---

## Scope

### Goal

Provide the **`claude`** engine backend so Untether can:

* Run Claude Code non-interactively via the **Agent SDK CLI** (`claude -p`). ([Claude Code][1])
* Run Claude Code interactively via permission mode (`--permission-mode plan --permission-prompt-tool stdio`) with a bidirectional control channel.
* Stream progress in Telegram by parsing **`--output-format stream-json --input-format stream-json --verbose`** (newline-delimited JSON). ([Claude Code][1])
* Support resumable sessions via **`--resume <session_id>`** (Untether emits a canonical resume line the user can reply with). ([Claude Code][1])

---

## UX and behaviour

### Engine selection

* Default: `untether` (auto-router uses `default_engine` from config)
* Override: `untether claude`

Untether runs in auto-router mode by default; `untether claude` or `/claude` selects
Claude Code for new threads.

### Resume UX (canonical line)

Untether appends a **single backticked** resume line at the end of the message, like:

```text
`claude --resume 8b2d2b30-...`
```

Rationale:

* Claude Code supports resuming a specific conversation by session ID with `--resume`. ([Claude Code][1])
* The CLI reference also documents `--resume/-r` as the resume mechanism.

Untether should parse either:

* `claude --resume <id>`
* `claude -r <id>` (short form from docs)

**Note:** Claude Code session IDs should be treated as **opaque strings**. Do not assume UUID format.

Untether passes the id (and the model) joined to its flag — `--resume=<id>`, `--model=<model>` — and refuses a value that starts with a dash or carries control characters before anything spawns (`runner.argv.invalid_value`). Claude Code 2.1.296 reads a dash-leading token after `--resume` as another flag (`claude -p --resume --version` prints the version), and a resume line typed in chat reaches the argv ([#1034](https://github.com/littlebearapps/untether/issues/1034), `utils/engine_argv.py`).

### Permissions

Untether supports two modes:

**Non-interactive (`-p` mode):** Claude Code can require tool approvals but Untether cannot answer interactive prompts. Users must preconfigure permissions via `--allowedTools` or Claude Code settings. ([Claude Code][2])

**Interactive (permission mode):** When `permission_mode` is set (e.g. `plan` or `auto`), Untether uses `--permission-mode <mode> --permission-prompt-tool stdio` to establish a bidirectional control channel over stdin/stdout. Claude Code emits `control_request` events for tool approvals and plan mode exits; Untether responds with `control_response` (approve/deny; a deny carries a `message` the model sees). Stdin is a pipe kept open for those responses; only the legacy `-p` path (no permission mode) uses a PTY (`pty.openpty()`).

Key control channel features:
* Session registries (`_SESSION_STDIN`, `_REQUEST_TO_SESSION`) for concurrent session support. The request, claim and question registries live in the engine-neutral `src/untether/interactive/` package ([#960](https://github.com/littlebearapps/untether/issues/960)); `runners.claude` re-exports the same objects, and `ClaudeResponder` (the registry's default responder) writes the `control_response`
* Owning process only ([#1306](https://github.com/littlebearapps/untether/issues/1306)): every `control_response` (a tap, auto-approve, auto-deny, hook answers, the MCP catalogue nudge) goes to the stdin in `_SESSION_STDIN` for the request's own session. The runner is shared by every chat, so there is no fallback to the runner's last spawn: a response with no pipe of its own is dropped and logs WARN `control_response.no_channel`
* Pending inputs released ([#1305](https://github.com/littlebearapps/untether/issues/1305)): a request's stored tool input and name (`_REQUEST_TO_INPUT`, `_REQUEST_TO_TOOL_NAME`; a whole file for Write) are dropped with the session's other registries when it ends with a card pending (`/cancel`, `/new`, a crash, the 4 h cap) and when the CLI withdraws a request Untether had queued to answer itself
* Approval cards show what Approve allows, deliberately unredacted ([#1586](https://github.com/littlebearapps/untether/issues/1586)); see "Diff preview in tool approvals"
* Protocol housekeeping requests (`initialize`, `hook_callback`, `mcp_message`, `rewind_files`, `interrupt`) are acknowledged automatically
* Tool requests (`can_use_tool`) are auto-approved only in autonomous modes, and never for `ExitPlanMode` / `AskUserQuestion`; in prompting modes (`default`, `manual`, `acceptEdits`) every one becomes a Telegram approval ([#749](https://github.com/littlebearapps/untether/issues/749), see "Permission modes" below)
* `ExitPlanMode` requests shown as Telegram inline buttons (✅ Approve Plan / ❌ Deny / 📋 Pause & Outline Plan) in `plan` mode; post-outline buttons add **Let's discuss** for plan discussion before approval
* `ExitPlanMode` requests silently auto-approved in `plan-auto` mode (no buttons shown), unless the chat's or topic's mode is stricter by then: the usual card, with a line that says why ([#1874](https://github.com/littlebearapps/untether/issues/1874), `control_request.plan_auto_overruled`). An unattended run without a mode of its own is denied, as in `plan`. The plan file must also hold what Claude wrote ([#1961](https://github.com/littlebearapps/untether/issues/1961)): else the plan is sent back once (`control_request.plan_changed`) and `plan_auto_held` keeps plan-auto from approving anything, the edits before a plan included, until the person approved a plan on an outline card (a message may have been queued before the card, so it doesn't count; [#1978](https://github.com/littlebearapps/untether/issues/1978)). A cron or webhook run is denied for the rest of its turn (`permission.unattended_deny reason=plan_changed`); `/at` and loop runs get the card. A plan older than the process is approved if it is as Claude last left it: `claude_plans.json` beside the config keeps a hash per plan file (at most 512). If not, or if it isn't known, it gets an outline card (`control_request.plan_from_before`, [#1979](https://github.com/littlebearapps/untether/issues/1979)); a cron or webhook run is denied. A write without a result passes if the file holds its text, or still what Claude wrote before, or doesn't exist yet; on 2.1.358 the result comes 3 to 11 ms before the request (5 of 5, 2026-12-31). Not covered: a sub-agent's own plan file, and one outside `<config dir>/plans`
* Text-based outline gate on ExitPlanMode after "Pause & Outline Plan" — the next request is held open on a card with its plan, however short. Only a request with no plan text at all (and no chat text of 200 characters or more) is refused, once per tap (`control_request.outline_guard_deny`, a note without buttons); a second one is held open on a card that says there is no plan text and has no Approve. The card's outline is the waiting request's own plan (the plan file, else `input.plan`; chat text only when there is neither), and text counts only from the tap to the verdict or the next turn. An approval always answers the request that is waiting, so nothing is approved ahead of time (the `da:` cards of 0.36.2 and earlier are no longer sent). No outline message, partial send or standalone rescue card offers Approve without the whole plan ([#1835](https://github.com/littlebearapps/untether/issues/1835)); the former time-based progressive cooldown was retired in [#570](https://github.com/littlebearapps/untether/issues/570) (upstream retry loop fixed in Claude Code ≥ 2.1.215)
* `📋 Plan (approved)` re-emit (#508): each `ExitPlanMode` control request is recorded per `request_id` (`ClaudeStreamState.exitplanmode_plans`) and settled only by a decision on that request. Its body becomes `last_exitplanmode_plan`, the prepend source, only when the request is approved: by Telegram Approve (`write_control_response`), by the `plan-auto` stamp, or by the post-outline `_DISCUSS_APPROVED` auto-approve. It is dropped on any denial or timeout. **The plan file is the source of truth, not `input.plan`.** On plan-file CLIs (seen on 2.1.284) Claude issues the plan-file `Write` and `ExitPlanMode` in the same message, and the CLI reads `input.plan` before the Write lands, so the input carries the *previous* plan. Untether tracks the parent's `Write`/`Edit`/`MultiEdit` calls to `<config dir>/plans/*.md` (`~/.claude` or `$CLAUDE_CONFIG_DIR`; subagent writes are ignored, and so is a write whose result is an error; an outline card that then no longer shows the plan is taken back, `control_request.plan_changed`) in `plan_writes`. Which file is the plan comes from the request itself: its input has `planFilePath` next to `plan` (seen from 2.1.332 on). Only without that is it the last plan file Claude tried to write; each request keeps its own record of that file and of the writes made before Claude's `ExitPlanMode` call (`plan_bases`): the CLI holds a later write until the card is answered, so it doesn't count ([#1860](https://github.com/littlebearapps/untether/issues/1860)). Approve on a plan card, with or without Pause & Outline, compares the plan with the one that the card is about once more just before the answer is written, as the CLI reads the plan file at the approval, not at its request (probed on 2.1.358: a file changed under the card was carried out), and sends the plan back if they differ, for example because a hook or a person changed the file ([#1856](https://github.com/littlebearapps/untether/issues/1856)), also when Claude's own write has no result yet ([#1913](https://github.com/littlebearapps/untether/issues/1913)); a file that had text when the card was made and is empty or gone at the tap counts as changed too. An ordinary card doesn't show the plan, so it is only offered for a file that holds what Claude wrote: `plan_written` keeps the text of its last `Write`, or of an `Edit` as the CLI reports it (`tool_use_result`: `originalFile`, `oldString`, `newString`, `replaceAll`, probed on 2.1.358). If the file says something else when Claude asks (a formatter hook, a sync tool, a person), when the write's result arrives, or at Approve, or if an Edit has no usable report or no result yet at Approve, the plan is sent back (`control_request.plan_changed`) and the next card is an outline card with the file as it is. A text approved on such a card counts as known; one that was shown but not approved gets the full card again, without the detour. A plan file that Claude hasn't written whole in this process (a resumed session) gets the outline card at once, without the detour ([#1913](https://github.com/littlebearapps/untether/issues/1913)). Not noticed: a change within milliseconds of the tap or of plan-auto's approval. At decision time the body is the content of a full `Write` that has no result yet (or whose file can't be read, for as long as that lasts), otherwise the file read from disk (at most 256 KiB, and only if it still resolves to a plan file, so a symlink can't point it elsewhere), otherwise `input.plan` as a fallback for CLIs without plan files. When the input disagrees with the file, Untether logs `claude.plan.stale_input` (INFO: `decision`, `plan_source`, `input_chars`, `file_chars`) and uses the file. On the input-only fallback, bodies you explicitly deny (❌ Deny) are remembered for the process, and an approved input identical to one of them logs `claude.plan.stale_input reason=matches_rejected` and prepends nothing. Pause & Outline and Let's discuss denials pass `rejects_plan=False`: they are procedural, not a verdict on the plan ([#793](https://github.com/littlebearapps/untether/issues/793))
* Truthful late taps ([#685](https://github.com/littlebearapps/untether/issues/685)): the CLI silently ignores a second answer to the same request, so "was this already answered?" comes from Untether's own state. `_HANDLED_REQUESTS` (LRU, 200) records *how* and *where* each request was resolved (`HandledControl`: `action`, `outcome` = answered / cancelled / expired, `channel_id`), and `classify_control_request()` maps a tap to `pending` / `in_flight` / `already_handled` / `cancelled` / `not_found`. Only a `pending` request is answered (`respond_to_control_request()`); the dispatcher reserves it synchronously in the early-toast hook (`_INFLIGHT_CONTROL_RESPONSES`, released in the dispatch `finally`), so of two concurrent taps only the first writes. A late tap toasts `Already answered — <what the first tap did>` / `No longer needed` / `This request has expired` and never logs `claude_control.sent`. An already-answered tap posts nothing in the chat ([#945](https://github.com/littlebearapps/untether/issues/945): in a group each such line was a paced send queued ahead of the keyboard-swap edit, keeping the answered buttons on screen 10–17 s); a withdrawn or expired one still posts its silent `⏹️` / `ℹ️` line. The synthetic `da:<session>` buttons classify before acting too, so a Deny → Approve double tap can't flip the verdict. A `cancelled` or `expired` record is never overwritten by a later answer (`expired` now comes only from a superseded `da:` button; the 5-minute sweep that also wrote it was retired in [#844](https://github.com/littlebearapps/untether/issues/844)). `send_claude_control_response()` stays as a bool wrapper for the AskUserQuestion callers (`True` for sent or already answered, `False` for not found / failed / cancelled)
* Tool-named approval logs ([#822](https://github.com/littlebearapps/untether/issues/822)): every `can_use_tool` request that reaches Untether logs INFO `control_request.received` (`request_id`, `tool_name`, `session_id`, `permission_mode` = the CLI's effective mode) before any branch decides it, so auto-approved and auto-denied requests are attributable too. The keyboard lines (`render_progress.inline_keyboard_found`, `progress_edits.keyboard_attach`), `control_response.sent` / `pipe_closed` / `write_failed` (plus `permission_mode`) and `claude_control.sent` carry `tool_name`; `request_id` joins them with the outcome lines (`control_response.auto_approved` / `auto_denied`). Only the tool's name is logged, never its input
* Chat-bound approvals ([#388](https://github.com/littlebearapps/untether/issues/388)): every tappable request (Phase-2 keyboard, held-open outline request, synthetic `da:<session>`) is bound at registration to the chat its buttons are posted in — the run's chat, `get_run_channel_id()` — in `_REQUEST_TO_CHANNEL` (every registration calls `interactive.registry.register()`, which binds via `bind_request_channel()`; a structural test pins that claude.py assigns `_REQUEST_TO_SESSION[...]` nowhere else, #960). `classify_control_request()` checks the binding **first**: a `pending` or `in_flight` request tapped from any other chat reads `not_found` (`reason=channel_mismatch`), toasts `This request has expired` and writes nothing, so a forged `claude_control:` callback (a modified client can send any callback data from any bot message it can see) can't answer another chat's request or learn its state. `claude_control.not_found` then carries `channel_id` and `origin_channel_id`. Internal callers that pass no chat (AskUserQuestion text answers) are unaffected; a pending id with no binding logs DEBUG `claude_control.origin_unbound`. Bindings are pruned by liveness, never by evicting a live id. Binding is to the chat, not the forum topic (topics share membership). An HMAC tag in `callback_data` was dropped: the longest callback is 62 of Telegram's 64 bytes, and a forger must already be an allowed user (#377). Opt-in originator binding: every registration also records the run's originator (`get_run_sender_id()`, the user whose message started the run) in `_REQUEST_TO_ORIGINATOR` (`control_request_originator()`, same liveness rules); `[transports.telegram] approval_originator_only = true` makes Telegram refuse taps and typed AskUserQuestion answers from anyone else. In a live session the originator stays the session starter
* Answered keyboards ([#229](https://github.com/littlebearapps/untether/issues/229), [#683](https://github.com/littlebearapps/untether/issues/683), [#771](https://github.com/littlebearapps/untether/issues/771)): a tap is written by the Telegram callback, which can't reach the run's stream state, so it records the answer in `_HANDLED_REQUESTS` and `_reconcile_handled_requests()` completes the request's action (`Permission resolved`), which is what takes its keyboard off the progress message. The pass runs on every assistant and user frame and on every prompted control request. A request whose keyboard was emitted in an earlier live-session turn (or while the session was idle) is retired silently instead, so the next turn's progress gets no stray `✓ Permission resolved` row ([#942](https://github.com/littlebearapps/untether/issues/942)). A normal approval is also completed by its tool call's `tool_result`; the Pause & Outline actions (`claude.discuss_approve.N` — the held-open ExitPlanMode and the outline-guard `da:<session>` button, which answers nothing on the wire) have no such mapping, so the reconcile pass is their only completion. Before #771 it ran only when another control request arrived, and after **Approve Plan** there usually isn't one
* CLI-withdrawn requests and unanswerable requests ([#684](https://github.com/littlebearapps/untether/issues/684)): the CLI has **no deadline** on a permission prompt (a request can wait indefinitely), and it withdraws one it no longer needs — interrupt, turn abort — with `{"type":"control_cancel_request","request_id":"<id>"}` (no `session_id`, no reply expected; any late answer is ignored). Untether writes nothing and retires the request from the run's own state: registries cleared, its action completed (`⏹️ Permission request withdrawn — Claude Code no longer needs an answer`, which drops the keyboard on the next render), the record marked `cancelled` so a tap toasts `No longer needed`, and a pending AskUserQuestion stops capturing the chat's next message. A cancel that lands while a tap is writing its answer leaves the registries to that writer and the tap reports `⏹️ Claude Code withdrew this request`. A held-open Pause & Outline request keeps its outline-message buttons until the run ends; a tap answers `No longer needed`. Logs `control_request.cancelled_by_cli` (INFO: `kind` = tool / ask / outline_hold, `age_s`, `had_action`, `inflight`); an id already answered or unknown logs DEBUG `cancel_after_answer` / `cancel_unknown`. Untether no longer auto-denies an old request either: the 5-minute sweep (`CONTROL_REQUEST_TIMEOUT_SECONDS`) was retired in [#844](https://github.com/littlebearapps/untether/issues/844), so a request waits for the user, the approval reminders or the 4 h cap. Instead, the run-level progress monitor logs **`control_request.unanswerable`** (WARN, once per request) for a request pending past `[watchdog] tool_timeout` when nothing can answer it: no `claude_control:` / `aq:` button on the run's live messages (turn 1's progress message until its result, the open follow-up/wake turn's, or an outline message) and no text-reply route (`no_keyboard`), or no stdin writer for the session (`no_session_writer`). Never auto-denied (the 4 h `abs_cap` stays the only backstop) and the live-session hold is unchanged; `session.summary` carries `unanswerable_control_requests`. **Standalone approval surface ([#929](https://github.com/littlebearapps/untether/issues/929)):** a request with no visible keyboard gets its own pushed message instead of waiting silently. Event path: a keyboard action that reaches the run-level `ProgressEdits` after the run's final was delivered (`_finalizing`, no follow-up turn open — typically a background agent's `can_use_tool` while the live session is idle, e.g. a PreToolUse hook `ask`) is sent at once as `🔐 A background agent needs your approval` with the agent's task label, the request title, the reason (`Reason: …`, from `decision_reason`; the in-turn approval title carries the same line, so the surface doesn't repeat it, [#939](https://github.com/littlebearapps/untether/issues/939)) and the request's own buttons, replying to the turn that launched the agent. Rescue path: any registered request older than 30 s with no button visible anywhere except other surfaces (and not answerable by a text reply) is surfaced with its tracked keyboard or a synthetic ✅ Approve / ❌ Deny. The surface re-posts itself with a push after 10 min and then every 30 min (`⏳ Still waiting for your approval (N min)`), replacing the previous copy, and is deleted (edited to `✅ No longer waiting.` if the delete fails) once the request leaves the registry (tap, CLI withdrawal, expiry), its action completes, or the run ends. Follow-up / wake turns ignore surfaced requests for their own pending-approval state. The approval is mapped to its own tool call (`can_use_tool.tool_use_id`, falling back to the newest tool_use for an id never seen as a tool_use), so a parallel agent's tool result no longer clears it. `control_request.received` adds `agent_id` and `decision_reason_type` (never the reason text). Logs `approval_surface.sent` (`source` = event / rescue, `reposts`, `replaced`), `approval_surface.retired` (`reason` = resolved / completed / run_end, `deleted`), WARN `approval_surface.send_failed`; `session.summary` carries `approval_surfaces`, the WARN `rescued`. Kill switch `[watchdog] detect_unanswerable_control_requests = false` (disables the canary and the rescue path; the event path has no switch). When the same session's real ExitPlanMode is held open after an outline-guard auto-deny, the earlier `da:<session>` escalation button is retired (`control_request.da_superseded`; a tap reads "This request has expired — replaced by the outlined plan") so it can't pause the live session until the 4 h cap

**Safety note:** `-p/--print` skips the workspace trust dialog; only use this flag in trusted directories.

---

## Config additions

Untether config lives at `~/.untether/untether.toml`.

Add a new optional `[claude]` section.

Recommended v1 schema:

=== "untether config"

    ```sh
    untether config set default_engine "claude"
    untether config set claude.model "claude-sonnet-5-5"
    untether config set claude.allowed_tools '["Bash", "Read", "Edit", "Write"]'
    untether config set claude.extra_args '["--chrome"]'
    untether config set claude.dangerously_skip_permissions false
    untether config set claude.use_api_billing false
    ```

=== "toml"

    ```toml
    # ~/.untether/untether.toml

    default_engine = "claude"

    [claude]
    model = "claude-sonnet-5-5" # optional (Claude Code supports model override in settings too)
    fallback_model = "claude-haiku-5-5" # optional: --fallback-model (comma-separated list allowed)
    permission_mode = "plan-auto"        # optional — see "Permission modes" below
    allowed_tools = ["Bash", "Read", "Edit", "Write"] # optional but strongly recommended for automation
    extra_args = ["--chrome"]           # optional: extra upstream CLI flags (e.g. --chrome opts into Claude-in-Chrome)
    dangerously_skip_permissions = false # optional (high risk; prefer sandbox use only)
    use_api_billing = false             # optional (keep ANTHROPIC_API_KEY for API billing)
    ```

Notes:

* `--allowedTools` exists specifically to auto-approve tools in programmatic runs. ([Claude Code][1])
* Claude Code tools (Bash/Edit/Write/WebSearch/etc.) and whether permission is required are documented. ([Claude Code][2])
* If `allowed_tools` is omitted, Untether defaults to `["Bash", "Read", "Edit", "Write"]`, sent only in the modes that take it: prompting modes send none, and `auto` sends only `Read` ([#1577](https://github.com/littlebearapps/untether/issues/1577); see "`--allowedTools` is mode-aware"). An `allowed_tools` you set is sent as written, in every mode.
* Untether reads `model`, `fallback_model`, `permission_mode`, `allowed_tools`, `extra_args`, `dangerously_skip_permissions`, and `use_api_billing` from `[claude]`.
* `permission_mode` is validated at config load against the same allowlist crons use ([#742](https://github.com/littlebearapps/untether/issues/742)); an unknown value raises a `ConfigError` instead of failing at subprocess spawn. See "Permission modes" below.
* `extra_args` lets you pass additional upstream `claude` CLI flags that Untether doesn't expose directly — for example `["--chrome"]` opts into the Claude-in-Chrome extension (otherwise gated off by Claude Code 2.1.x), or `["--strict-mcp-config"]` / `["--mcp-config", "path"]` for MCP tweaks. Flags Untether manages internally (`-p`, `--print`, `--output-format`, `--input-format`, `--resume`/`-r`, `--continue`/`-c`, `--permission-mode`, `--permission-prompt-tool`, `--permission-prompts`, `--allowedTools`/`--allowed-tools`, `--allow-account-switch` ([#1639](https://github.com/littlebearapps/untether/issues/1639): resume across accounts), and `--fallback-model` while `fallback_model` is set) and the approval bypasses (`--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions`, a bare `--`) are rejected at config-load with a `ConfigError` naming the flag (never its value), in every spelling — `--flag=value` and short clusters such as `-pc` included ([#209](https://github.com/littlebearapps/untether/issues/209); see [Security → Engine CLI flags](../../../how-to/security.md#engine-cli-flags-extra_args)). A default engine with a refused flag won't start; any other engine is disabled (`failed to load`). Mirrors `codex.extra_args`. `--include-hook-events` is **not** reserved: Untether adds it itself in control-channel mode (see "Async hooks" under Live sessions) and skips its own copy when `extra_args` already carries it, so configs that already pass it keep working ([#812](https://github.com/littlebearapps/untether/issues/812)).
* `dangerously_skip_permissions = true` adds `--dangerously-skip-permissions`, which outranks `permission_mode` and every `/planmode` choice (the CLI reports `bypassPermissions`), so no Telegram approvals are shown. Since 0.36.0 Untether logs one `claude.config.dangerously_skip_permissions` WARN per process when it is set ([#209](https://github.com/littlebearapps/untether/issues/209)). It is the only accepted way to request a bypass; the same flag in `extra_args` is refused.
* By default Untether strips `ANTHROPIC_API_KEY` from the subprocess environment so Claude Code uses subscription billing. Set `use_api_billing = true` to keep the key.
* `fallback_model` adds `--fallback-model=<value>` on both the control-channel and legacy `-p` paths ([#1124](https://github.com/littlebearapps/untether/issues/1124)). It is validated like `model` (no leading `-`, no spaces) and may be a comma-separated list. The CLI does not mark the flag print-only; probe 8 (CLI 2.1.328) ran a control-channel spawn with it. When the CLI switches models it emits `system/model_fallback`, which the existing model-safeguard row already renders ([#814](https://github.com/littlebearapps/untether/issues/814)).

### Permission modes

Derived from **Claude Code CLI 2.1.228** (verified 2026-08-12). The
canonical set lives in `runners/run_options.py`
(`CLAUDE_CLI_PERMISSION_MODES`); `tests/test_claude_permission_modes.py`
re-derives it from the installed binary and fails on drift.

| `permission_mode` | Flag sent to the CLI | Meaning |
|---|---|---|
| `default` | `--permission-mode default` | Reads only; everything else prompts |
| `manual` | `--permission-mode manual` | Documented alias for `default` (CLI ≥ 2.1.200) |
| `acceptEdits` | `--permission-mode acceptEdits` | Reads, in-scope file edits, common filesystem commands |
| `plan` | `--permission-mode plan` | Research only; edits blocked until the plan is approved |
| **`plan-auto`** | `--permission-mode plan` | **Untether-only sugar** — plan mode with `ExitPlanMode` auto-approved |
| `auto` | `--permission-mode auto` | Claude Code's own classifier-gated auto mode |
| `dontAsk` | `--permission-mode dontAsk` | Auto-denies anything that would prompt; only pre-approved tools run |
| `bypassPermissions` | `--permission-mode bypassPermissions` | Skips all checks |

`plan-auto` is the **only** value Untether translates. Every other value
reaches the CLI verbatim.

> **Renamed in 0.35.5rc8 ([#741](https://github.com/littlebearapps/untether/issues/741)).**
> `plan-auto` was spelled `auto` until 0.35.5rc7, which shadowed the CLI's own
> `auto` mode and made it unreachable. Stored chat prefs are rewritten once,
> at first load, guarded by a `permission_mode_migrated` flag in
> `telegram_chat_prefs_state.json` — it must be one-shot, because after the
> rename `auto` is a value the user can legitimately *choose* from the UI, and
> a per-read rewrite would make the new mode permanently unreachable. A TOML
> `permission_mode = "auto"` is never rewritten: it now means the CLI's auto
> mode. See "Config audit" below for the WARN that says so.

**Config audit ([#751](https://github.com/littlebearapps/untether/issues/751), 0.35.5rc15).**
`build_runtime_spec` runs `untether.permission_audit` against the *parsed*
config at startup and on every config reload (`config_watch` passes
`reason="reload"`). Crons are resolved to their engine the way the dispatcher
does (`engine` → the project's `default_engine` → the default engine) and only
Claude ones count; crons are skipped while `[triggers] enabled = false`. Three
WARNs, each logged once per change of its entry set (an unrelated reload is
silent; a reload that adds an entry re-emits the whole list; a reload that
clears it resets silently), and TOML is never rewritten:

* `claude.permission_mode.auto_semantics_changed` — `entries`
  (`engines.claude`, `triggers.crons[<id>]`; capped at 50, `count` is the
  total), `reason` (`startup` / `reload`), `config_path`, `note`. Log-only;
  it is kept through 0.36.x and removed in 0.37.0, so upgrades straight from 0.35.4 still see it. It replaces the old
  one-shot WARN in `_validate_permission_mode`, whose process latch swallowed
  every reload and which never saw crons.
* `trigger.unattended_approval_risk phase=config` — crons whose explicit mode
  waits for a tap nobody gives: `default` / `manual` / `acceptEdits`
  (`waits_for="tool approval"`) and `plan` (`"plan approval"`; its
  `ExitPlanMode` is never auto-approved). `plan-auto`, `auto`, `dontAsk` and
  `bypassPermissions` never warn (`CLAUDE_TAP_REQUIRED_MODES` in
  `run_options.py`). Spent `run_once` crons are skipped (they no longer fire).
  A cron without a mode inherits the chat's `/planmode` or engine config,
  which the static audit doesn't guess at: `telegram/loop.py` logs the same
  event with `phase=dispatch`, `trigger`, `mode` and `source`
  (`cron` / `chat_pref` / `engine_config`) when a `cron:` or `webhook:` run
  reaches Claude in one of those modes, once per (trigger, mode) per process.
  `/at` and `/loop` runs are excluded — a person scheduled them from the chat.
* `trigger.cron.permission_mode_invalid` — a cron with no `engine` that
  resolves to Claude and whose mode Claude doesn't accept (e.g.
  `"bogus-typo"`). The cron validator can't catch this without knowing the
  default engine, and a `ConfigError` would disable every trigger, so it is a
  WARN; the run would fail at spawn.

**Requested vs effective mode ([#751](https://github.com/littlebearapps/untether/issues/751), security).**
The CLI does not warn when it can't honour `--permission-mode`: `auto` that
it can't run (auto mode turned off with `permissions.disableAutoMode`, a model
or gateway without it) silently runs as `default`, with nothing on stderr
(findings Q3, probe Z9, taken on Haiku 4.5). `new_state` records the mode the first
`system/init.permissionMode` should report
(`ClaudeStreamState.requested_permission_mode`: `plan-auto` → `plan`,
`manual` → `default` — probe P1b shows `--permission-mode manual` reports
`default` — and `bypassPermissions` whenever
`dangerously_skip_permissions = true`, which overrides the mode). On the
**first** init of the process only (compaction and live turns re-emit `init`;
mode changes after start arrive as `system/status`), a difference logs
`claude.permission_mode.mismatch` (`requested`, `effective`, `model`,
`resumed`, `prompting_rearmed`) and adds a warning row after the
`StartedEvent`: `⚠️ Asked for <requested> mode — Claude Code is running
<effective>`, plus ` (auto mode isn't available for this model)` when `auto`
was asked for. Resumed runs are checked too: a `--resume` reports the flag's
mode, not the stored one (probe P1). If the effective mode is a prompting mode
(`default` / `acceptEdits`) and the run was classed autonomous,
`state.prompting_mode` is **re-armed** (row suffix `; approvals will be
requested`): every later stage-6 `can_use_tool` routes to Telegram instead of
being blanket-approved. `system/init` precedes every control request, so no
request slips through first. A gate is never disarmed on a CLI report (e.g.
`default` asked, `bypassPermissions` reported). **Implicit allowlist in `auto` ([#1577](https://github.com/littlebearapps/untether/issues/1577)):**
`auto` sends only `Read` from the default `--allowedTools Bash,Read,Edit,Write`
(`claude_implicit_allowed_tools()`, shared with the #1145 webhook audit). A
downgraded run keeps its allow rules at stage 5, so the full list let Bash,
Edit and Write run with no card (live probe, CLI 2.1.346, 2026-12-12: `haiku` +
`--permission-mode auto` + `permissions.disableAutoMode` reports `default` and
runs an allowlisted Bash redirect, which is refused without the allowlist).
Probe P2 (CLI 2.1.285) showed the allowlist does not bypass auto's classifier on
a supported model, so dropping it costs nothing there. Haiku 5.5 supports
`auto` on 2.1.346; the downgrade is now reached through settings or a gateway.
An explicit `allowed_tools` is still sent verbatim.

**Interaction with `--permission-prompt-tool stdio`.** Untether passes the
prompt tool alongside *every* mode, and the two compose rather than conflict:

* Prompting modes (`default`, `manual`, `acceptEdits`) raise a
  `control_request` for every tool the mode doesn't cover; each becomes a
  Telegram approval (with a diff preview for Edit/Write). Autonomous modes
  (`plan`, `plan-auto`, `auto`, `dontAsk`, `bypassPermissions`) only surface
  `ExitPlanMode` and `AskUserQuestion`; see the table below
  ([#749](https://github.com/littlebearapps/untether/issues/749)). `/planmode`
  and `/config` describe each mode from one table,
  `telegram/commands/_permission_mode_text.py`, whose wording is tied to
  `is_claude_prompting_mode()` by a test
  ([#747](https://github.com/littlebearapps/untether/issues/747)). The
  buttons cover `acceptEdits` (shown as **off (acceptEdits)**), `plan`
  (**on (plan)**), `plan-auto` and `auto`; `default` / `manual` (both shown
  as `manual`), `dontAsk` and `bypassPermissions` are config-only and show
  their own name; no stored override reads **engine default**.
* **`AskUserQuestion` still raises a `can_use_tool` control_request in `auto`
  mode** (probed on 2.1.228 against Untether's exact argv), so ask-mode option
  buttons keep working. This was the load-bearing question for
  [#741](https://github.com/littlebearapps/untether/issues/741): adopting
  upstream `auto` does not cost Untether its interactivity.
* `ExitPlanMode` does not arise in `auto` — there is no plan gate — so the
  outline gate and `_DISCUSS_APPROVED` machinery apply to `plan` / `plan-auto`
  only.
* When auto mode's classifier blocks an action 3 times consecutively or 20
  times in total, Claude Code falls back to prompting: from the third
  consecutive block on, each blocked action arrives at Untether as a
  `can_use_tool` with `decision_reason_type: "classifier"` and a
  `decision_reason` like *"3 consecutive actions were blocked…"* (zero-token
  probe, CLI 2.1.287, 2026-10-02; re-confirmed on 2.1.327). In an attended
  `auto` run it gets an Approve/Deny card ([#882](https://github.com/littlebearapps/untether/issues/882));
  in an unattended (cron / webhook) run it is denied ([#835](https://github.com/littlebearapps/untether/issues/835)).
  An Approve does not reset the CLI's consecutive-block counter (the next
  blocked action escalates again); a Deny lets routine calls carry on with no
  cards (2026-11-18 probe rows A2c, A2f).

**Plan re-arm in live sessions ([#383](https://github.com/littlebearapps/untether/issues/383), 0.35.5rc15).** An approved `ExitPlanMode` moves the CLI to `prePlanMode ?? "default"` — `default` for a session started in plan — and reports it as `system/status{status:null,permissionMode:"default"}`. A live session (#776) used to stay there for every later turn. The runner now tracks the effective mode (`ClaudeStreamState.effective_permission_mode`, from every `system/init.permissionMode`, `system/status` frames with a `permissionMode`, and the ack of its own request; `claude.permission_mode.changed`) and, in a chat whose configured mode maps to CLI `plan` (`plan`, `plan-auto`), sends the parent-initiated `{"type":"control_request","request_id":"ut_plan_rearm_<sid>_<n>","request":{"subtype":"set_permission_mode","mode":"plan"}}` when the session has left plan. Never for prompting modes (`default` / `manual` / `acceptEdits`) or the other autonomous modes (`auto` / `dontAsk` / `bypassPermissions`), never outside a live session, and never unless the CLI reported `plan` at least once in this process (so it can't fight `--dangerously-skip-permissions`, which overrides `plan`). One request in flight at a time. `plan-auto` is re-armed before follow-ups and idle steers only, not at the idle boundary (Decision 6: its rubber stamp would approve a planned wake turn anyway, so planning it costs a plan-model call and an `ExitPlanMode` round trip for no check). Logs `claude.permission_mode.rearm_sent` (`reason` = `idle` / `agents_done` / `followup` / `steer`), `rearm_ack`, `rearm_failed` (WARN; the session is closed once idle and the next message resumes a fresh `--permission-mode plan` process), `rearm_write_failed`. Kill switch `[watchdog] rearm_plan_mode = false`. Plan mode switches a haiku session's model to `claude-sonnet-5-5` while planning, so re-planned follow-ups cost what they did before live sessions. **Plan-mode writes (CLI ≥ 2.1.285, [#882](https://github.com/littlebearapps/untether/issues/882)):** plan mode no longer blocks a `Write` internally — it raises `can_use_tool` with `decision_reason_type:"mode"`. Since #882 that request gets an Approve/Deny card in an attended `plan` chat (approved in `plan-auto`), instead of being approved; see "Ask-class requests in autonomous modes" below.

Auto mode requires a model and gateway that support it and an
organisation (or settings file) that has not set `permissions.disableAutoMode`. On CLI 2.1.285
an unsupported model does **not** fail the run: the CLI starts in `default`
and says so only in `system/init.permissionMode`, which Untether compares
with the request (see "Requested vs effective mode" above).

**Unattended runs ([#835](https://github.com/littlebearapps/untether/issues/835), 0.35.5rc17).** Cron and webhook runs (`RunContext.trigger_source` `cron:` / `webhook:`, the shared `context.unattended_trigger()` predicate that also drives the #751 dispatch WARN) carry `EngineRunOptions.unattended_trigger`, set by the single trigger-override applier `telegram/loop._apply_trigger_overrides` at all three resolution sites (`run_job`, live follow-up and steer comparisons). `new_state` arms `ClaudeStreamState.unattended_trigger` / `unattended_mode` (the configured Untether mode; `bypassPermissions` under `dangerously_skip_permissions`) on the control channel only. Stage 6 then never waits and never approves what an attended run would have asked about:

| Point in stage 6 | Unattended behaviour | `reason` |
|---|---|---|
| Autonomous auto-approve, mode `auto` / `dontAsk` / `bypassPermissions` | deny every request (they're all ask-class: `ask` rules, hook `ask`, `requiresUserInteraction` MCP tools, critical-path `rm`, auto's classifier fallback; `dontAsk` auto-denies anything that would prompt, so whatever still arrives is ask-class too) | `ask_class` |
| Autonomous auto-approve, mode `plan` / `plan-auto` | deny whatever an attended run would show a card for (the #882 table below): plan-mode edits and no-reason non-research tools in `plan` (`plan_mode`), and any non-routine reason or ask flag in either (`ask_class`). Research tools approved as before; `plan-auto`'s `mode` edits of the file/shell tools approved. **Changed in #882:** plan / plan-auto used to approve every non-routine reason, and `plan-auto` everything | `plan_mode` / `ask_class` |
| Person-only request (`requires_user_interaction`), any mode | deny (#882) | `person_only` |
| Diff-preview gate would fire | deny (skipping it would approve an unseen write) | `diff_preview` |
| Anything left before the outline gate (ExitPlanMode in `plan`, AskUserQuestion, prompting-mode tools, a #751-re-armed downgraded `auto`, other request types) | deny | `would_wait` |

`plan-auto`'s ExitPlanMode stamp, the `ask_questions = false` deny and every attended path are unchanged. A denial goes on `auto_deny_queue` (`{"behavior":"deny","message":…}`, no `interrupt`), is never registered for a tap, logs WARN `permission.unattended_deny` (`tool_name`, `trigger_source`, `session_id`, `request_id`, `permission_mode`, `effective_permission_mode`, `reason`, `turn_denials`) and adds one `🔒 Unattended run — denied <tool>: nobody to approve it` note row per turn. The message tells Claude this is an unattended run and to continue without the action or stop and report (ExitPlanMode: give the complete plan as the final answer; AskUserQuestion: proceed on reasonable defaults). At the result, `usage["unattended"] = {"trigger", "mode", "denied": {tool: n}}` becomes the final's footer `🔒 unattended (cron:<id>) · denied Write ×2, ExitPlanMode — nobody to approve`, with a what-to-change hint once per trigger per process. `control_request.received` carries `unattended=`. **Live sessions:** the marker is part of the options equality, so a human reply into an idle cron process closes it (`options_changed`) and resumes attended. That includes a reply to a cron turn that is still running (its progress or a wake-turn message): the running task carries the trigger's `RunContext`, so `send_with_resume` passes it through `context.attended_context()`, which keeps project/branch and drops `trigger_source` / `permission_mode` / `model` / `reasoning` (log `trigger.reply_context_attended`); the reply waits on the session lock until the cron process closes (idle grace after its turn, or the background hold), then resumes in a fresh attended process; a `/steer` into a *busy* cron turn folds into the unattended process and that turn stays fail-closed. Background wake turns of the cron process stay unattended. Recovery re-runs (auto-continue, #631, #572) stay inside the run's options scope, so they stay unattended. `at:` / `loop:` runs are attended.

**Webhooks never inherit bypass ([#1142](https://github.com/littlebearapps/untether/issues/1142)).** A `webhook:` run whose `bypassPermissions` would come from the chat, `[claude] permission_mode` or `dangerously_skip_permissions = true` runs with `--permission-mode default` instead (the skip flag is dropped), so the `would_wait` deny above refuses anything that would ask. WARN `claude.webhook_bypass_downgraded` (`trigger`, `origin` = `chat` / `toml` / `dangerously_skip_permissions`) once per trigger and origin per process. Crons are unchanged.

#### The six-stage permission pipeline, and where Untether sits ([#749](https://github.com/littlebearapps/untether/issues/749))

A tool call passes through six stages inside Claude Code before it runs. Only
two of them are Untether's:

| Stage | Decided by | Untether's lever |
|---|---|---|
| 1 · hooks | `PreToolUse` hooks | — |
| 2 · deny rules | `permissions.deny` in settings | — |
| 3 · ask rules | `permissions.ask` in settings | — |
| 4 · mode logic | `--permission-mode` (incl. auto's classifier) | chooses the mode |
| **5 · allow rules** | `permissions.allow` + **`--allowedTools`** | **sends or omits the allowlist** |
| **6 · prompt** | `--permission-prompt-tool stdio` → `can_use_tool` | **approves, denies, or routes to Telegram** |

Reaching **stage 6 means every earlier stage declined to decide** — it is
unresolved permission work by definition. Until 0.35.5rc9 Untether
blanket-approved every stage-6 request except `ExitPlanMode` and
`AskUserQuestion`, in *all* modes. Combined with `--allowedTools
Bash,Read,Edit,Write` at stage 5, that made `default`, `manual` and
`acceptEdits` behave indistinguishably from `bypassPermissions`.

rc9 makes the stage-6 gate mode-derived (`is_claude_prompting_mode`, carried
onto the run as `ClaudeStreamState.prompting_mode`):

| Mode class | Modes | Stage 6 behaviour |
|---|---|---|
| **Prompting** | `default`, `manual`, `acceptEdits` | **Every** tool routes to a Telegram approval |
| **Autonomous** | `plan`, `plan-auto`, `auto`, `dontAsk`, `bypassPermissions` | `ExitPlanMode` / `AskUserQuestion` route; since #882 so does every ask-class request (table below); routine research is approved |

Autonomous modes keep the narrow set deliberately. `DEFAULT_ALLOWED_TOOLS`
only covers `Bash`/`Read`/`Edit`/`Write`, so `Glob`, `Grep`, `WebFetch` and
`Task` already arrive at stage 6 under `plan`. Gating them would raise an
approval button per tool in the fleet's most-used mode while buying no safety
— plan mode blocks writes internally, verified by probe G on CLI 2.1.228 (a
`Write` was never created and never surfaced as a `can_use_tool`). **Probe G no
longer holds on CLI 2.1.285:** plan mode now raises a `can_use_tool`
(`decision_reason_type: "mode"`) for a non-plan-file `Write`. Since #882 that
request gets a card (below).

#### `--allowedTools` is mode-aware ([#749](https://github.com/littlebearapps/untether/issues/749))

Stage 5 runs *before* the prompt, so the allowlist is the stronger of the two
levers: whatever it covers never reaches a Telegram approval no matter what
stage 6 does. Since 0.35.5rc9 Untether sends it only where it doesn't
contradict the mode.

| Mode | Allowlist sent | Resulting gate |
|---|---|---|
| `default` | ✗ | every tool prompts |
| `manual` | ✗ | every tool prompts |
| `acceptEdits` | ✗ | reads, in-scope edits and common filesystem commands auto-run in the CLI; every other tool prompts |
| `plan` | ✓ | reads pre-approved; file-tool writes reach stage 6 as `mode` and get a card (#882). With auto mode available the CLI drops `Bash` from the allowlist and its plan classifier reviews shell commands (2026-11-18 probe P3) |
| `plan-auto` | ✓ | as `plan`, plus `ExitPlanMode` rubber-stamped |
| `auto` | `Read` only ([#1577](https://github.com/littlebearapps/untether/issues/1577)) | classifier decides at stage 4; stage 6 is the fallback path. If the CLI runs `default` instead, Bash, Edit and Write prompt |
| `dontAsk` | ✓ | **only** the allowlisted tools can run — see below |
| `bypassPermissions` | ✓ | no checks |
| *(unset)* | ✓ | legacy `-p` path, no control channel |

`DEFAULT_ALLOWED_TOOLS` itself is unchanged (`Bash`, `Read`, `Edit`, `Write`)
— rc9 changes *when* it is sent, not what it contains; since #1577 `auto`
trims it to `Read` (`claude_implicit_allowed_tools()`). An explicit
`[engines.claude] allowed_tools` always wins, in every mode; when it applies
in a prompting mode Untether logs
`claude.allowed_tools.prompting_mode_override` (INFO, once per mode per
process) so the interaction is discoverable rather than silent.

> **`dontAsk` is deliberately more than the CLI's `dontAsk`** (decisions.md
> D-6). Untether's `dontAsk` = the CLI's `dontAsk` **plus** `Bash`, `Read`,
> `Edit` and `Write` pre-approved. The CLI's own `dontAsk` auto-denies
> anything that would prompt, so without an allowlist it cannot run any tool
> at all (probe F). Those four are adopted as a defensible core surface for a
> locked-down agent — this is an owned product decision, not inherited
> plumbing. Narrowing it to `Read,Glob,Grep` would make the mode genuinely
> read-only and closer to its documented "locked-down CI" purpose; revisit if
> `dontAsk` acquires real usage.

#### Ask-class requests in autonomous modes ([#882](https://github.com/littlebearapps/untether/issues/882), 0.36.2)

Ask rules (stage 3) are decided before allow rules, so `--allowedTools` can't
pre-empt them: the CLI hands the host exactly the calls it wants a person to
decide, tagged with `decision_reason_type` and flags. `_autonomous_ask_reason`
(`runners/claude.py`) reads those **raw** fields and is fail-closed: it lists
what may be approved, and any mode, reason or flag value it doesn't know is an
ask. Probe matrix (CLI 2.1.327, subscription):
`docs/findings/2026-11-18-claude-882-ask-class-matrix.md`.

| Configured mode | Request | Attended | Unattended |
|---|---|---|---|
| any (incl. prompting) | `requires_user_interaction` set (not `false`), tool not `ExitPlanMode` / `AskUserQuestion` | deny + 🔒 note with `claude --resume <id>` (no one-tap Approve; the CLI executes on `allow`) | deny `person_only` |
| `bypassPermissions` / `auto` / `dontAsk` / unknown or unset | anything else (ask rule, hook ask, `safetyCheck`, classifier escalation, no reason) | card | deny `ask_class` |
| `plan` / `plan-auto` | `matched_ask_rule` set, `classifier_approvable` ≠ `true`, or `default_to_no` ≠ `false` | card | deny `ask_class` |
| `plan` / `plan-auto` | any reason other than `mode` (`rule`, `hook`, `safetyCheck`, `classifier`, `workingDir`, `other`, `asyncAgent`, a future value, a non-string) | card | deny `ask_class` |
| `plan` | `mode` (any tool, incl. a subagent's with `agent_id`) | card | deny `plan_mode` |
| `plan-auto` | `mode` on `Edit` / `Write` / `MultiEdit` / `NotebookEdit` / `Bash` | approve (D2-A: the plan is rubber-stamped anyway) | approve |
| `plan-auto` | `mode` on any other tool (e.g. an MCP write) | card | deny `plan_mode` |
| `plan` | no reason, CLI in `plan` (or before the first init), tool not in `_PLAN_READ_ONLY_TOOLS` (Glob, Grep, Read, WebFetch, Task, Agent, …) | card | deny `plan_mode` |
| `plan` / `plan-auto` | no reason, otherwise (research, or `plan` after Approve Plan) | approve (diff preview still applies) | approve |

`_PLAN_ROUTINE_REASONS` ships empty and can never hold a member of
`_NEVER_ROUTINE_REASONS` (test-enforced); a value joins only when the docs don't
call it a prompt, a probe sees it on routine research and the subscription
dev-bot check agrees. Every card logs INFO `control_request.ask_class_prompt`
(`request_id`, `tool_name`, `reason` = `ask_class` / `plan_mode`,
`decision_reason_type`, `permission_mode`, `agent_id`; names only) — join on
`request_id` with `control_request.received`. Person-only denials log INFO
`control_request.person_only_denied`. `suppress_always_allow_rule` isn't read:
the Claude keyboard has no "Always allow" button. `ExitPlanMode` also carries
`requires_user_interaction: true` (probe EP), which is why both question tools
are excluded before the flag is read. **Known limit:** a subagent still in plan
after the parent left it sends `mode` (gated), but a subagent edit with no
reason after the parent left plan is approved: Untether can't see a subagent's
own mode. `--permission-prompts none` is not a replacement for #835: it also
removes `ExitPlanMode` and `AskUserQuestion` from the tool set.

#### Why a card asks ([#1816](https://github.com/littlebearapps/untether/issues/1816), 0.36.3rc9)

A `can_use_tool` card opens with *Claude needs your OK* (*Claude's auto mode needs your OK* when the CLI's effective
mode is `auto`; *(sub-agent)* when the request has an `agent_id`), then a `Reason:` line from `_control_why`: the CLI's
`decision_reason` text (secrets masked, 600 characters, a cut stated), else a sentence for `decision_reason_type`.
CLI 2.1.358 has eleven types: `rule`, `hook`, `classifier`, `mode`, `safetyCheck`, `workingDir`, `sandboxOverride`,
`subcommandResults`, `permissionPromptTool`, `asyncAgent` and `other`. `other`, an unknown type, and a request with
neither field in `auto` mode say that Claude Code didn't give a reason. A request with neither field in any other mode
gets no line: there, asking is routine. The input itself is never masked (#1586); the reason text never reaches the log.

**`--permission-prompt-tool` is a hidden flag** — it is absent from
`claude --help`, so its continued existence can only be established by
spawning the binary. `tests/test_claude_permission_modes.py::
test_750_permission_prompt_tool_flag_still_accepted` does that by passing the
flag with its argument missing and reading commander's error, which costs zero
tokens. That probe is rc9's entire mitigation for
[#750](https://github.com/littlebearapps/untether/issues/750): if Anthropic
ever drops the flag, CI fails there instead of five fleet hosts failing in
production.

---

## Environment variables

The Claude runner modifies the subprocess environment before spawning `claude`:

| Variable | Behaviour |
|----------|-----------|
| `UNTETHER_SESSION` | Set to `1`. Signals to Claude Code plugins (hooks, rules, agents) that the session is running via Untether/Telegram. Plugins can check `[ -n "${UNTETHER_SESSION:-}" ]` in shell hooks to adjust behaviour — e.g. skip blocking Stop hooks that would displace the user's requested content in Telegram's single-message output. See [PitchDocs](https://github.com/littlebearapps/lba-plugins) for a reference implementation. From v0.36.2 Untether keeps the answer written before a Stop hook continued the turn ([#1375](https://github.com/littlebearapps/untether/issues/1375), register below), but the skip still spares the reader the hook's follow-up. |
| `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_ENTRYPOINT` | Removed when inherited ([#1124](https://github.com/littlebearapps/untether/issues/1124)): both pass the `CLAUDE_CODE_` prefix allowlist when Untether is started from a Claude Code shell. `CHILD_SESSION` makes the CLI silently decline the scheduled-run offer; an inherited entrypoint (for example a hosted surface's) changes managed-settings loading and request attribution. Untether sets no entrypoint of its own, so the CLI picks its default. |
| `ANTHROPIC_API_KEY` | Stripped from the environment by default so Claude Code uses subscription billing. Set `use_api_billing = true` in `[claude]` config to keep the key and use API billing instead. |
| `CLAUDE_ENABLE_STREAM_WATCHDOG` | Set to `1` via `setdefault` ([#322](https://github.com/littlebearapps/untether/issues/322)). Enables the upstream stream watchdog so Claude Code aborts cleanly on SSE idle timeout instead of hanging. User overrides via shell env still win. |
| `CLAUDE_STREAM_IDLE_TIMEOUT_MS` | Set to `300000` (5 min) via `setdefault` ([#342](https://github.com/littlebearapps/untether/issues/342)). Matches the undici idle-body timeout that motivated [#322](https://github.com/littlebearapps/untether/issues/322) and Untether's `[watchdog] stuck_after_tool_result_timeout` default. As of v0.35.3 ([#438](https://github.com/littlebearapps/untether/issues/438)) this default is user-configurable via `[watchdog] claude_stream_idle_timeout_ms` (range 30 s – 30 min) for deployments that hit upstream Anthropic API stalls on long opus 4.7 1M plan-mode generations. Shell-set values still win via `setdefault`. The earlier 60 s value tripped on `opus · max` legitimate chain-of-thought windows. |
| `MCP_TOOL_TIMEOUT` | Set to `120000` (2 min) via `setdefault` ([#322](https://github.com/littlebearapps/untether/issues/322)). |
| `MAX_MCP_OUTPUT_TOKENS` | Set to `12000` via `setdefault` ([#322](https://github.com/littlebearapps/untether/issues/322)). |

This is not a security mechanism — `UNTETHER_SESSION` is a simple presence flag. It carries no credentials and poses no risk if set outside Untether. See the [environment variables reference](../../env-vars.md) for all variables.

### Boundary: `env -i` wrap and runtime audit ([#361](https://github.com/littlebearapps/untether/issues/361))

After `[claude].env()` returns the filtered allowlist, the runner wraps the resolved cmd with `env -i KEY=VAL …` so the resolved environment at exec time is exactly that allowlist — even if upstream Claude Code, a wrapper script, or PAM `/etc/environment` would otherwise inject host vars after the parent's `env=` kwarg is honoured. The structured `subprocess.spawn` log redacts each KV value (`KEY=***`) so allowlisted provider keys aren't logged verbatim into journald.

A companion runtime audit (gated by `[security] env_audit = true`, default true) samples `/proc/<claude_pid>/environ` on first `system.init` and emits one `claude.env_audit.leaked_var` WARNING per non-allowlisted name observed (dedup per session per name). Linux-only; non-Linux silently no-ops.

**Known upstream limitation:** Claude Code itself can re-introduce host vars at the Bash-tool subprocess level (e.g. when Bash is invoked with `-l` or `-i` it sources `~/.profile` / `~/.bashrc`). The audit only covers Claude's own process env, not its descendants. See [security how-to](../../../how-to/security.md#known-upstream-limitation) for operator mitigation guidance.

### Reasoning levels (`--effort`)

`--effort` accepts `low`, `medium`, `high`, `xhigh`, `max`. The `xhigh` level was added in v0.35.2 ([#351](https://github.com/littlebearapps/untether/issues/351)) for Claude Code CLI v2.1.114+ — it sits between `high` and `max` and is exposed in `/config → 🧠 Effort`. Set it per chat or topic with `/reasoning` or the inline menu; `--effort` is passed only when such an override is set. There is no `[engines.claude] reasoning` key (the runner never reads one) — without an override Claude Code uses its own default (`effortLevel` in `~/.claude/settings.json`, which `/config` shows as the engine default).

### Post-result idle timeout + "✓ turn complete" hint ([#333](https://github.com/littlebearapps/untether/issues/333))

> **0.35.5rc11:** with live sessions on (the default) the post-result phase is owned by the live-session lifecycle below; this watchdog keeps only the pre-result silence cap ([#592](https://github.com/littlebearapps/untether/issues/592)). The text below describes `[watchdog] live_sessions = false`.

After Claude Code emits its final `result` event the bidirectional CLI can sit alive for up to ~36 min before exiting on its own, leaving Untether's progress message looking stuck. The runner now closes that gap two ways:

1. **Footer marker** — every successful `result` event arms a supplementary `StartedEvent` with `meta={"complete": "✓ turn complete"}`, which `markdown.format_meta_line` renders alongside model / effort / permission / trigger so the user sees the turn boundary immediately. Errored results don't emit the hint (no false "complete" tag on a failure). Live-session follow-up and wake turns get the same marker on their finals from the bridge ([#798](https://github.com/littlebearapps/untether/issues/798)).
2. **Server-side timer** — `_post_result_idle_watchdog` arms `result_received_at` and closes stdin (`this_proc_stdin.aclose()`) once the deadline passes, after which the CLI hits stdin EOF and exits cleanly (rc=0). Claude's auto-continue safety gate excludes any run that parsed a `result` (the `saw_result` latch, [#716](https://github.com/littlebearapps/untether/issues/716)) so the clean exit will not phantom-resume the session.

Configure via `[watchdog]`:

* `post_result_idle_enabled` — default `true`. Explicit kill-switch.
* `post_result_idle_timeout` — seconds (default `600`, range 30–3600).

Approval-state guard: if `_REQUEST_TO_SESSION` or `_PENDING_ASK_REQUESTS` has live entries for the session the timer re-arms instead of closing — prevents orphaning a button-click `control_response` mid-flight.

Two structlog events for ops: `claude.post_result_idle.deferred` (approval guard fired) and `claude.post_result_idle.closing_stdin` (deadline passed cleanly). The per-poll `claude.post_result_idle.tick` (every ≤30 s) logs at INFO only while the timer is armed, or while an approval/ask is pending (`pending_requests`/`pending_asks` > 0 — the "waiting on the user" marker, [#696](https://github.com/littlebearapps/untether/issues/696)); an unarmed tick — every in-progress turn, and every tick of a live session, whose post-result idle `_live_session_lifecycle` owns — is DEBUG. Arming emits one INFO `claude.post_result_idle.armed` edge ([#799](https://github.com/littlebearapps/untether/issues/799)). With live sessions on, the watchdog still owns the #592 pre-result silence cap (each turn) and the #333 stdout-closed-but-alive subcountdown; only its post-result close branch stands down.

#### This watchdog is PERMANENT, not a transitional workaround ([#569](https://github.com/littlebearapps/untether/issues/569))

The post-result idle watchdog, its SIGTERM/SIGKILL subcountdown, and the stuck-after-`tool_result` detector ([#322](https://github.com/littlebearapps/untether/issues/322)) all exist because Claude Code's `--output-format stream-json` intermittently **stops producing output and never exits**. Upstream status, checked 2026-05-29 and unchanged as of 0.35.4rc8:

* [anthropics/claude-code#39700](https://github.com/anthropics/claude-code/issues/39700) — "stream-json intermittently hangs — process stops producing output and never exits" — **CLOSED / NOT_PLANNED**
* [anthropics/claude-code#30333](https://github.com/anthropics/claude-code/issues/30333) — "ResultMessage never emitted in headless SDK mode" — **CLOSED / NOT_PLANNED**

Because upstream declined to fix both, this machinery is a **permanent mitigation**. Do not mistake it for retire-able dead code during a future cleanup, and do not remove the post-result limbo SIGTERM timeout — it also bounds the MCP-child and memory leaks tracked in [#590](https://github.com/littlebearapps/untether/issues/590) / [#592](https://github.com/littlebearapps/untether/issues/592).

**Constraint on [#527](https://github.com/littlebearapps/untether/issues/527) (unified predicate-based stall detector):** that refactor changes *when Untether warns*. It must not drop the kill-the-hung-process path (`_post_result_idle_watchdog` → SIGTERM → SIGKILL). **The detector decides messaging; the watchdog decides survival. They must stay decoupled.**

Full audit: [#569](https://github.com/littlebearapps/untether/issues/569).

### `Stream idle timeout - partial response` classification ([#438](https://github.com/littlebearapps/untether/issues/438))

When Claude fails with `API Error: Stream idle timeout - partial response received`, the runner's `_extract_error` now appends a one-line classification to the user-visible message:

* **Type-A (mid-generation)** — `num_turns ≥ 1 && duration_api_ms > 0`. Suggests raising `[watchdog] claude_stream_idle_timeout_ms` to ride out longer SSE silences (typical for opus 4.7 1M plan-mode generations).
* **Type-B (cold-start zero-byte stall)** — `num_turns ≤ 1 && duration_api_ms == 0`. Tells the user explicitly that raising the timeout will **not** help — it's an upstream Anthropic API outage, not a local watchdog miscalibration.

A bounded auto-retry for Type-A shipped as an opt-in ([#572](https://github.com/littlebearapps/untether/issues/572)): `[watchdog] stream_idle_auto_retry` (default `false` while the upstream API is unstable) resumes the run up to `stream_idle_max_retries` times (default 1, range 1–3) as a normal resumed run. Type-B never retries.

### `rate_limit_event` surfacing ([#349](https://github.com/littlebearapps/untether/issues/349) / [#790](https://github.com/littlebearapps/untether/issues/790))

Claude Code's `rate_limit_event` is a **quota-status snapshot** (`status` = `allowed` / `allowed_warning` / `rejected`, plus `resetsAt`, `rateLimitType` and per-window `unifiedWindows` utilization), sent whenever an API response moves the rounded usage — not only when throttled. Only a `rejected` snapshot that paid extra usage isn't covering is treated as a throttle: the runner renders `⏳ Rate limited until 17:30 AEST (~30 min)` from the stream's own `resetsAt` and latches `rate_limit_wait_until` (clamped to 24 h) so the stall detector treats the gap as an expected wait. `allowed` heartbeats are stashed on `ClaudeStreamState.rate_limit_windows` and otherwise ignored; `allowed_warning` produces at most one `⚠️ … limit N% used` note per window. Before #790 the schema modelled a shape the CLI never sends, so every heartbeat decoded as "bare" and the [#657](https://github.com/littlebearapps/untether/issues/657) fallback showed a fake `~60s` throttle every few minutes; bare events now latch nothing. Full decision table: [stream-json cheatsheet](stream-json-cheatsheet.md#rate_limit_event).

**Usage hold for triggers ([#1694](https://github.com/littlebearapps/untether/issues/1694)).** A `rejected` snapshot with a future `resetsAt` for an account-wide window (`five_hour`, `seven_day`, `seven_day_overage_included`) also arms a host-wide hold per auth namespace (`_USAGE_HOLD`, keyed by `CLAUDE_CONFIG_DIR` like the #692 latch). Until `resetsAt`, or until any result succeeds, the trigger dispatcher skips cron and webhook Claude runs before announcing them (`telegram/budget_notice.skip_if_usage_held`), with one quiet notice per chat per hold. The reset time is Claude's own: Untether never guesses a window. Per-model weekly windows (`seven_day_opus`, `seven_day_sonnet`) and `overage` don't hold, because other models still run. Attended prompts, `/at` and loop fires are never held. The hold lives in memory, so a restart forgets it and the next refused run arms it again.

`ClaudeStreamState.rate_limit_total_s` accumulates throttle time (extension-only for repeats against one deadline); structured `claude.rate_limit_event` logs `status`, `rate_limit_type`, `resets_at`, `retry_after_s`, `retry_after_source` (`resets_at` / `retry_after_ms` / `reset_ts` / `result_error` / `action_required` / `default` / `bare` / `stale` / `covered_by_overage`), `count` and `cumulative_s`.

### `system/api_retry` back-offs ([#792](https://github.com/littlebearapps/untether/issues/792))

When an API call fails with a retryable error (429/529/5xx/connection), Claude Code emits `system/api_retry` with `attempt`, `max_retries`, `retry_delay_ms`, `error_status` and an `error` category before backing off. The runner renders one updating note per retry sequence (`🔁 API error 529 (overloaded) — retrying in 8s (attempt 2/10)`) and latches `api_retry_wait_until` so the bridge's stall monitor treats the back-off as an expected wait (`awaiting_api_retry()`, reason `api_retry_waiting`) rather than a hang. `claude.api_retry` logs at INFO, WARN on the final attempt. Shapes in the [stream-json cheatsheet](stream-json-cheatsheet.md).

### Context usage ([#819](https://github.com/littlebearapps/untether/issues/819))

The progress, final and live-turn header lines end with Claude's context-window use: `done · claude · 1m 36s · step 10 · 62% ctx`. No emoji and no footer segment; the segment is omitted whenever the value is unknown. Research: [`docs/findings/2026-09-30-claude-sdk-control-permissions-context.md`](../../../findings/2026-09-30-claude-sdk-control-permissions-context.md) Q5.

- **Numerator** — `input_tokens + cache_creation_input_tokens + cache_read_input_tokens` of the latest **main-thread** assistant `message.usage` (frames with a `parent_tool_use_id` and `<synthetic>` frames are skipped, as the CLI's own `/context` skips them). This is the usage part of `/context`'s total; `/context` also adds a local estimate of messages after the last response (tool results, queued input), so **during a tool loop the header reads lower than `/context`** and converges at each new response.
- **Denominator** — `result.modelUsage.<model>.contextWindow`, learned per model on each `result` (`claude.context.window_learned`, INFO, once per model) and persisted to `context_windows.json` beside the config (atomic write only when a value changes, lazy-loaded once per process, 64-entry cap; a bad file or failed write logs WARN `claude.context.windows_load_failed` / `windows_save_failed` and is otherwise ignored). A model id ending in `[1m]` (the session's `system/init` model, or the frame's) with the other id equal to its base resolves to 1 000 000 first. Then, per id (the frame's model, then the session's): the learned window, else a seed table of current models (`_KNOWN_CONTEXT_WINDOWS`: Opus/Sonnet 5.x and Fable 5.x → 1M, Haiku 4.5 → 200k), so `% ctx` shows from the first step after a restart (0.36.0rc5). The seed assumes the account's standard window: if an account is served a smaller one, `% ctx` reads low until that model's first `result`, after which the learned value wins and persists. Dated ids are never fuzzy-matched to a base id: a miss logs `claude.context.window_miss` (DEBUG) and shows nothing until the model's first final.
- **Rounding** — `Math.round` half-up in integer maths, matching `/context`. A value over 100 is shown as 100 after one `claude.context.over_window` WARN per (session, model).
- **After a compaction** (`system/compact_boundary`) the segment disappears until the next main-thread response (`post_tokens` excludes the system prompt and tools, so it would under-report).
- **Configured autocompact windows** (`--autocompact` in `extra_args`, settings `autoCompactWindow`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`) are not read: the header divides by the model window, `/context` by the configured one, so ours reads lower. Exact parity via the `get_context_usage` control request is tracked in [#833](https://github.com/littlebearapps/untether/issues/833) (not scheduled); the value above is the only `% ctx` source today.

The value travels as an `ActionEvent` of kind `telemetry` (id `claude.context`, phase `updated`, `detail.context_pct` / `context_used` / `context_window` / `model`), emitted only when the integer percentage changes. `ProgressTracker` stores it apart from the actions (no step, never a running tool, never folded or exported). In a live session the runner re-emits the current value right after each `TurnEvent(started)` (a turn's tracker starts empty), holds changes that arrive between turns until the next turn opens, and forwards result-time telemetry before the `TurnEvent(completed)`. `usage["context"]` (`pct`, `used`, `window`, `model`) rides on the result for the `runner.completed context_pct=` log field only. Display switch: `[progress] show_context_usage` (default `true`, re-read per run). Claude only; the Codex half is [#832](https://github.com/littlebearapps/untether/issues/832).

### Compaction ([#819](https://github.com/littlebearapps/untether/issues/819))

When Claude Code compacts the conversation, automatically as the context fills or on a `/compact` command, the progress message shows one `🗜️` row for it. The row counts as one step. Frame shapes are in the [stream-json cheatsheet](stream-json-cheatsheet.md#context-usage-and-compaction-819); real transcripts from CLI 2.1.285 are in `tests/fixtures/claude_{compaction,autocompact,compact_empty}_2.1.285.jsonl`.

| Frame | Row |
|---|---|
| `system/status {"status":"compacting"}` | `▸ 🗜️ Compacting context…` (the CLI re-sends it every 30 s while compacting, which updates the same row) |
| `system/status {"status":null,"compact_result":"success"}` | `🗜️ Context compacted` (completed emoji-led rows carry no ✓, [#868](https://github.com/littlebearapps/untether/issues/868)) |
| `system/compact_boundary {"compact_metadata":{…}}` | the same row becomes `🗜️ Context compacted · 182k → 41k tokens (auto)` (no arrow without `post_tokens`) |
| `system/status {"status":null,"compact_result":"failed","compact_error":…}` | `🗜️ Compaction failed · <error>` (warning, `claude.compaction.failed` WARN) |
| `system/status {"status":null}` with a row open | `🗜️ Compaction skipped` (a PreCompact hook skipped it) |
| `system/status {"status":null,"permissionMode":…}` with no row open | nothing (#383's mode-change edge) |

Both subtypes go through the one `status` / `compact_boundary` registration in `_SYSTEM_SUBTYPE_HANDLERS`. Each boundary logs `claude.compaction` (`trigger`, `pre_tokens`, `post_tokens`, `cumulative_dropped_tokens`, `duration_ms`, `result`), clears `% ctx` until the next response, and marks the next non-tool_result `user` frame as the compaction summary. That summary is not a fresh prompt, so it doesn't reset the #544/#333 per-turn scalars. The flag also clears at every result and turn open.

**Session compaction count ([#1182](https://github.com/littlebearapps/untether/issues/1182)).** The boundary's `action_completed` carries `detail["compaction"] = True`; it is the only flagged event. The `success` status row completes the same action id (flagging it too would count every compaction twice), and failed or hook-skipped compactions aren't flagged. The bridge counts flagged completions per session in `session_costs.json` and shows the total after the %: `18% ctx (1)`, or `🗜️ 1` in the gap after a boundary when there is no %. Native source: `system/compact_boundary` (CLI 2.1.332). Sessions are not seeded from the CLI's transcript (native-first rule 3), so a session started outside Untether starts at 0. A manual `/compact` only counts inside the live window (#834).

**What the capture showed (2026-10-01, Haiku).** Auto compaction **does** fire in `-p` stream-json mode. The earlier probe (Z11) never reached the threshold, because the CLI's `Read` dedupe keeps a re-read file out of the context. It runs between a `tool_result` and the next API request, inside the turn, sends no fresh `init`, and its boundary frame has no `session_id`. A manual `/compact` sends a fresh `init` between the `status` and the boundary frame, then a replayed `<local-command-stdout>Compacted </local-command-stdout>` (`isReplay: true`) and a result with `num_turns: 0`, `duration_api_ms: 0` and an empty `result`. `/compact` on a session with no history sends no compaction frames at all: the answer is a `<synthetic>` "Error: No messages to compact". The summary frame carries `isSynthetic: true`; `isCompactSummary` was not on the wire. `message.model` equals the `modelUsage` key (`claude-haiku-4-5-20251001` for both).

**Liveness.** `runner.py` counts `system/status` and `system/compact_boundary` frames as liveness (`last_stdout_at`, `event_count`), but they never become `last_event_type`, the same rule as #812's hook frames. A CLI that dies mid-compaction after a `tool_result` still looks like `user` to auto-continue. Ring labels: `status:<value|null>`, `compact_boundary`. Each `compacting` frame latches `compaction_wait_until` for 120 s (`awaiting_compaction()`). The bridge's stall chooser picks the `compacting` expected wait (reason `compacting`, demoted `subprocess.approval_pending` INFO, no auto-cancel) ahead of `running_tool`, and the stuck-after-tool_result detector stands down (`progress_edits.stuck_after_tool_result.suppressed reason=compacting`). The latch is bounded: four missed heartbeats and a wedged compaction is an ordinary stall again. `/export` keeps one start and one finish per compaction (the heartbeats are skipped).

**The `/compact` 0-turn result.** A successful manual compaction ends in a 0-turn, 0-ms, empty result, the same shape as the [#596](https://github.com/littlebearapps/untether/issues/596) empty resume. The segment's compactions ride on `usage["compaction"]` (`count`, last `trigger` / `pre_tokens` / `post_tokens` / `result`, `manual_success`) on both the `CompletedEvent` and a live `TurnEvent`. `manual_success` is narrow: every compaction recorded in the segment is `manual` with `compact_result: success` (so it reached a boundary), and the result is not an error. Only then does the bridge skip the #596/#631 anomaly (decided on the raw answer first). The final gets the body `🗜️ Context compacted · 51k → 2.2k tokens (manual)` and status `done`, and the session stays live. An auto or failed compaction followed by a 0-turn result still takes the quarantine-and-fresh path, because a poisoned session can auto-compact on resume and *then* return the empty result. The #776 resume guard never absorbs a compaction's result. `runner.completed` logs `compactions=` and `compaction_trigger=`.

**`/compact` from Telegram.** Inside a live session's idle window it is injected raw, so it compacts. The runner opens the follow-up turn at the `compacting` frame, which gives the rows their own message. Outside the window the run is resumed with the preamble-prefixed text, so the CLI treats it as prose. Handling a bare `/compact` there is still open ([#834](https://github.com/littlebearapps/untether/issues/834), not scheduled).

### Safeguard stops ([#814](https://github.com/littlebearapps/untether/issues/814))

Anthropic's safeguards can stop a response (HTTP 200, `stop_reason: "refusal"`). Claude Code then either re-runs it once on the same model (unless `CLAUDE_CODE_DISABLE_REFUSAL_RETRY` is set), switches to a fallback model (`switchModelsOnFlag`), or ends the turn. Before 0.35.5rc14 none of this was visible: the assistant frame's `stop_reason` wasn't decoded and `system/informational` was dropped. CLI facts: [`docs/findings/2026-09-29-claude-rc14-cli-surface.md`](../../../findings/2026-09-29-claude-rc14-cli-surface.md) §B.

**Signals** (shapes in the [stream-json cheatsheet](stream-json-cheatsheet.md#safeguard-stops-and-model-fallback-814)): a main-thread assistant frame with `message.stop_reason == "refusal"` (+ `stop_details.category`), deduped by message id; the `system/informational` notice `"<Model>'s safeguards stopped the response above · continuing once with that noted"` (outcome `retried`); `system/model_refusal_fallback` (outcome `switched`; `scope: "local"` = a subagent fell back and the session model is unchanged); `system/model_refusal_no_fallback` (outcome `not_retried`). A refused frame with no CLI reaction by the turn's result resolves to `retried` if more output followed, else `not_retried`. The refusal frame and the CLI's reaction to it feed one per-turn tally, so a paired stop counts once. System subtypes dispatch through `_SYSTEM_SUBTYPE_HANDLERS` in `runners/claude.py`.

**Rendering.** One updating progress row per turn (`claude.safeguard.<turn>`): `🛡️ <model> safeguards stopped a response · retried once | switched to <model> | not retried (×N)`, titled with the model named by the event, never a hard-coded one. The row is `ok=True`; a stop never marks the run as an error. The tally rides on `usage["safeguard"]`, so it reaches both the run's `CompletedEvent` and a live `TurnEvent(completed)`. The bridge adds a footer line (`🛡️ safeguards stopped N response(s) · <outcome>`, placed on the last chunk of a split final like the other footer lines, #770) and, the first time a session sees a stop, one `💡` hint link: [real-time cyber safeguards](https://support.claude.com/en/articles/14604842-real-time-cyber-safeguards-on-claude) for category `cyber`, else [automatic model fallback](https://code.claude.com/docs/en/model-config#automatic-model-fallback). A `not_retried` stop with no answer gets an explanatory body instead of an empty final. A stopped wake turn is never folded into the #777 status message.

**Related banners.** `system/model_fallback` (overloaded / model not found — not a safeguard stop) renders `↪️ Switched model <a> → <b> (<trigger>)` and logs `claude.model_fallback`. Other `informational` banners at level `warning` / `notice` render a generic `⚠️` / `ℹ️` row; `info` / `suggestion` are log-only (`claude.informational`, DEBUG) until the level mix has been audited.

Logs: `claude.safeguard_stop` (INFO, once per resolved stop: `model`, `source` = `stop_reason|informational|model_refusal_fallback|model_refusal_no_fallback`, `category`, `outcome`, `fallback_model`, `turn`, `turn_count`, `session_count`), `claude.model_fallback`, `claude.informational`. A notice that lands after the turn's result (live sessions) is still counted and logged, but no row is drawn. The live check is opportunistic only: never provoke a refusal on purpose.

### Per-session background-task tracking ([#346](https://github.com/littlebearapps/untether/issues/346) / [#347](https://github.com/littlebearapps/untether/issues/347) / [#776](https://github.com/littlebearapps/untether/issues/776))

Claude Code can arm long-running work and end its turn while the work continues: `Monitor`, `Bash run_in_background=true`, background `Agent`/`Task` (the default for subagents), `ScheduleWakeup`, `RemoteTrigger`.

**Native task map (0.35.5rc11+).** Claude Code reports its own background-task lifecycle on stream-json (`system/task_started`, `task_progress`, `task_updated`, `task_notification`, `background_tasks_changed`; shapes in the [stream-json cheatsheet](stream-json-cheatsheet.md)). `translate_claude_event` folds them into `ClaudeStreamState.tasks` (`ClaudeTask` by `task_id`). A task *holds the live session open* (`ClaudeTask.holds_session`) iff it is `is_backgrounded` and its status is `running`/`pending`. That includes a subagent's own backgrounded task (`owned_by_subagent`), which outlives the agent that started it; before [#801](https://github.com/littlebearapps/untether/issues/801) the idle close killed one mid-run. A subagent's foreground tools (`is_backgrounded=false`) don't count. `task_updated.patch.status` / `task_notification.status` end a task. The `background_tasks_changed` snapshot is the parent's own list, so it reconciles only top-level tasks (`is_live_background`: backgrounded, not `owned_by_subagent`), and wake-turn attribution (#785) likewise uses only top-level tasks. Registration and end are logged as `claude.task.registered` / `claude.task.ended` ([#662](https://github.com/littlebearapps/untether/issues/662)). `claude.task.registered` is logged once per `task_id`, by whichever event names it first (`source=snapshot|task_started`); the `task_started` that follows a snapshot placeholder logs `claude.task.confirmed` (adds `tool_use_id`, `subagent_type`), and a resumed id logs `claude.task.revived` ([#1003](https://github.com/littlebearapps/untether/issues/1003)). **Foreground → background ([#876](https://github.com/littlebearapps/untether/issues/876), [#825](https://github.com/littlebearapps/untether/issues/825)).** The CLI moves running foreground work to the background itself — a foreground command past its `timeout` (it then gets 30 min from the move), a message arriving while it runs, Ctrl+B, an agent's `autoBackgroundMs` — and reports it as `task_updated{patch:{is_backgrounded:true}}`. Untether honours that patch, a `background_tasks_changed` listing of a known parent-owned foreground task, and (fallback) a parent-owned foreground task's `task_notification` reaching an idle parent (`claude.task.backgrounded source=task_updated|snapshot|idle_notification`). The task then holds the live session — before, the idle close could kill it — and, when the parent launched it, labels its wake turn (`🔔 Background task finished — <task>` instead of `🔔 Claude continued`). A subagent's moved command holds the session too (#801) but never labels a turn.

**Resumed tasks (0.35.5rc13+).** When Claude sends a finished background agent back to work (e.g. `SendMessage` — "send it back to re-check"), the CLI reuses the **same** `task_id` and emits a fresh snapshot listing it plus a new `task_started`. That task is *revived*: its status goes back to `running`, `ended_at` is cleared, `started_at` resets to the revival and `ClaudeTask.revived_count` increments, logged as `claude.task.revived` (INFO for background tasks; `prior_status`, `ended_ago_s`, `source`). `task_started` and a `task_updated` patch with a live status revive at once. A snapshot that lists an ended id revives it only if the task ended at least 5 s earlier; a listing inside that window overlaps the end events and is ignored (`claude.task.snapshot_revive_skipped`, DEBUG). Likewise, a snapshot that omits a task revived under 5 s ago predates the revival and does not end it (`claude.task.snapshot_end_deferred`, DEBUG); the resumed run's own `task_updated` ends it as usual. `task_progress` never revives a task, because it carries no status and a late one must not hold the session open. Revival also clears the task from the #785 announced set, and a turn completing while the task is live again does not mark it announced, so the resumed run's finish opens a normal `task_finished` wake turn. Before this fix the task stayed terminal, `live_tasks` read 0, and the idle close SIGINT'd the resumed agent partway through its work ([#801](https://github.com/littlebearapps/untether/issues/801)).

Once the CLI emits any task event, the native map is authoritative for Monitor / Bash-bg / Agent-bg liveness. The older tool_use handles (`live_monitors`, `live_bg_bashes`, `live_bg_agents` with their bounded age-outs, [#374](https://github.com/littlebearapps/untether/issues/374) / [#573](https://github.com/littlebearapps/untether/issues/573) / [#646](https://github.com/littlebearapps/untether/issues/646)) remain only as a fallback for CLIs that never emit task events. So the CLI 2.1.302 change that runs a subagent's own Agent calls in the foreground by default needs no change: probed on 2.1.330 (2026-11-22, [#1172](https://github.com/littlebearapps/untether/issues/1172)), the nested `tool_use` omits `run_in_background` and carries the outer Agent's id as `parent_tool_use_id`, its `task_started` says `is_backgrounded: false`, and the outer Agent's `task_started` always comes first, so the native map (foreground, no hold, no #777 row) already decides while the legacy handle registered from the input is ignored. `ScheduleWakeup` and `RemoteTrigger` emit no task events, so they keep their handles, and a pending ScheduleWakeup is tracked from its confirmation text ("scheduled for … (in 94s)") plus a 60 s grace. `has_live_background_work()`, `session_live_bg_count()` and the `background_task_summary()` footer all read one counting function, so they can't disagree.

### Live sessions ([#776](https://github.com/littlebearapps/untether/issues/776))

In control-channel mode (a permission mode is set) the Claude CLI keeps running after a `result`: a finished background task, each Monitor line and a firing ScheduleWakeup each start a new turn by themselves, and a user line written to stdin while idle runs as another turn. Before 0.35.5rc11 Untether stopped reading at the first `result` and closed stdin, so those turns ran invisibly (or died — closing stdin stops background work), and SIGTERM/quarantine later sent the next follow-up to a fresh session. Probe evidence: [`docs/findings/2026-09-27-claude-live-session-probes.md`](../../../findings/2026-09-27-claude-live-session-probes.md).

A live session idling between turns still holds its process, so it counts toward the pre-spawn guard's `max_concurrent_engine_runs` ceiling and per-run RAM reserve; a follow-up written into it is never checked, because it spawns nothing. A new Claude run checks the guard before anything is registered or spawned ([#838](https://github.com/littlebearapps/untether/issues/838)).

A pending control request pauses the idle-close timers (only the 4 h cap applies); a request the CLI withdraws (`control_cancel_request`) is retired at once and no longer pauses them ([#684](https://github.com/littlebearapps/untether/issues/684)).

**Stream.** The run is still `StartedEvent → ActionEvent* → CompletedEvent` (turn 1, the user's message). The runner keeps reading; every later turn is a `TurnEvent(started) → ActionEvent* → TurnEvent(completed)` segment with a `reason`:

| reason | trigger | Telegram header |
|---|---|---|
| `task_finished` | a `task_notification` preceded the turn | 🔔 Background task finished — <task>; with several tasks `🔔 N background tasks finished — A · B · C (+N more)` (first three names, 40 chars each; [#825](https://github.com/littlebearapps/untether/issues/825)) |
| `monitor_event` | a Monitor task is live, no notification | 📡 Monitor — <monitor> (sent silently) |
| `scheduled_wakeup` | `command_lifecycle(started)` with an unknown uuid | ⏰ Scheduled wake-up |
| `followup` | `command_lifecycle.command_uuid` matches a line Untether injected | none — a normal reply under the follow-up |
| `hook_rewake` | an `asyncRewake` hook **that started in an earlier turn** exited 2 while idle (or the result's `origin.kind` is `task-notification` after one did; [#828](https://github.com/littlebearapps/untether/issues/828)), or a hook that started while idle, ran ≥ 1 s and exited 2 just before the turn opened (≤ 3 s, open-time only; [#923](https://github.com/littlebearapps/untether/issues/923)) | 🪝 Hook feedback — <hook event> (always pushed, never folded) |
| `no_query` | completion only: the CLI's empty no-query result (`num_turns: 0`, `duration_api_ms: 0`, no text, `origin.kind: "task-notification"`) closed a turn its `init` opened as `unknown` / `hook_rewake` ([#928](https://github.com/littlebearapps/untether/issues/928)) | none — never rendered, accounted or pushed |

Background subagent events (tagged `parent_tool_use_id`) arriving while the parent is idle do not open a turn. Only a top-level background task's `task_notification` attributes a turn — a subagent's own task (`owned_by_subagent`, or not `is_backgrounded`) is ignored for labels (`claude.turn.notification_ignored`), and the registered task description is preferred over the notification summary. The CLI often starts the wake turn on a background agent's result *before* any task event names it, so it opens `unknown`: if the task ends during that turn, the turn completes as `task_finished` for it (`claude.turn.retro_attributed`; the bridge delivers the real header); if it ends within 30 s after, it is paired with that turn (`claude.turn.task_end_paired`). Either way the task's own notification turn that follows carries `detail.already_announced` and is delivered without a push — one buzz per finish ([#785](https://github.com/littlebearapps/untether/issues/785)). A second top-level task that ends while a `task_finished` turn is open (the CLI folds its notification into that turn) is added to the turn at its completion — `detail.tasks` / `task_ids` grow, `detail.late_tasks` names it, `already_announced` is dropped (`claude.turn.late_tasks_attributed`) — and the router re-heads the final with every name and pushes it (`live_turn.late_tasks_attributed`), keeping the opening task's reply anchor. A later CLI turn opened only by that task's notification is then `already_announced`; a substantive one (tools, a long answer) is still delivered as its own message, while a short restatement folds into the status message — the same trade-off as #785 ([#825](https://github.com/littlebearapps/untether/issues/825)). Only a task the model **could have seen** in that turn is added: the CLI hands a finished task's notification to the model at its next request, so the runner counts the turn's model requests (distinct top-level assistant message ids, `turn_model_requests`) and adds a late task only if a request began after it ended. One that ended after the last request began (R17-821: 124 ms before the result, the body already saying "B is still running") goes to `pending_late_tasks` (`claude.turn.late_tasks_deferred`) and is not announced; the CLI's own wake turn for it, which opens `unknown` because no task event is left to name it, is attributed to it at completion if it is non-empty (`num_turns > 0`, an answer) and its `origin.kind` is `"task-notification"` or absent (explicit `"human"` or other non-task origins neither steal the heading/anchor nor consume `pending_late_tasks`; logs `claude.turn.late_tasks_carried`; 120 s window), so it gets `🔔 Background task finished — <task>` instead of `🔔 Claude continued`. If that task id is revived while an `unknown` wake turn is open, its unexpired deferred entry is removed from `pending_late_tasks` and parked turn-scoped (preserving its timestamp, `origin_turn` and generation) so a non-empty `origin.kind == "task-notification"` reply retains its heading while `followup`, explicit `"human"`, ambiguous missing-origin, empty and expired (>120 s) turns stay pruned and independent of any new finish for the same id. When another task also finishes during that `unknown` wake (retro-attributed via `turn_ended_tasks`), non-empty `task-notification` / missing-origin results consume and merge any answered unexpired `pending_late_tasks` alongside it (preserving explicit `"human"`, empty-turn, age, unrelated `task_finished` turn and distinct same-id generation protections) so deferred entries cannot linger for a later unrelated turn. The CLI's empty no-query result in between (below) keeps them pending.

**No-query results ([#928](https://github.com/littlebearapps/untether/issues/928)).** The CLI writes an empty result with no model call for each task notification it answered together with others, and for the agent hand-back notice: `num_turns: 0`, `duration_api_ms: 0`, an empty `result` and `origin.kind: "task-notification"` (documented on `SDKResultMessage.origin`). These used to open a `reason=unknown` turn and log a full `runner.completed` (about 18 % of fleet runs). They also armed the 30 s #785 pairing window, so a later task's finish could be marked `already_announced` against an invisible turn and lose its push, and with `consolidate_wake_turns = false` they arrived as an empty `🔔 Claude continued` message. Now `_is_no_query_result` (that content plus `origin`, no `structured_output` or `local_command`, no aborted `terminal_reason`) decides. If no turn is open and no follow-up is pending, the result is absorbed before it opens one (INFO `claude.turn.no_query opened=False`): no turn number, idle hint, task notification or pairing window is spent. If an `init` already opened an `unknown` or `hook_rewake` turn with no model request, text, compaction or task end, that turn closes as `reason=no_query` (`claude.turn.no_query opened=True`). `completed_turns` isn't bumped, so "Stop at limit" doesn't wait on it. The retro chain and the plan re-arm recompute are skipped, and a hook hint the turn spent is restored for the real rewake turn that follows. The bridge drops the turn without a final, `runner.completed`, `/stats` entry, fold or push (DEBUG `live_turn.no_query_dropped`), and `/export` leaves out its heading. A no-query result on a turn that opened `task_finished` is left as it was.

**Delivery.** `FollowupTurnRouter` (bridge) gives each turn a fresh tracker, a progress message only if the turn runs >5 s, uses a tool or raises an approval (approval/plan/question keyboards attach to it), then a new final with the header, replying to the message whose turn launched the task it reports on — each `ClaudeTask` records its `origin_turn`, a wake turn's `TurnEvent.detail` carries `task_ids` + `origin_turn`, and the router maps turns to the message each answered (the run's prompt, or an injected follow-up's own message; unknown → the run's prompt; a retro-attributed `unknown` turn is re-anchored before its final is sent) ([#795](https://github.com/littlebearapps/untether/issues/795)); outbox files are delivered per turn, from the run's own `.untether-outbox/run-<hash>/` folder, which every turn of the live session keeps ([#1594](https://github.com/littlebearapps/untether/issues/1594)); turn messages are aliases of the live run in `running_tasks` so replies and `/cancel` reach it. `/cancel` (or `/new`) of an in-flight follow-up or wake turn renders it like a first-turn cancel (`cancelled · claude · Ns`, log `live_turn.cancelled turn= reason=cancel`), not as an error; a turn whose result carries `terminal_reason` `aborted_streaming` / `aborted_tools` is rendered the same way, with its cost delta, budget check and `runner.completed` still accounted first. Genuine process loss (crash, cap, close grace, lifecycle-initiated closes) keeps the error final, with `close_reason=` on `live_turn.interrupted` ([#806](https://github.com/littlebearapps/untether/issues/806)).

**Errored first result ([#900](https://github.com/littlebearapps/untether/issues/900)).** A live session's run only returns when the session closes, while each wake final is sent as it arrives, so an errored first result (e.g. a usage cap) held for the post-return path was overtaken by a background task's wake final. It is now delivered immediately (`final.error_delivered_early`) when it is a real CLI `result` in a live session, not a cancel or an aborted turn, and no post-return recovery would act on it; when an empty-resume resend, auto-continue or the #572 stream-idle retry would, it is held for the post-return path (`final.error_held_for_recovery`). `/cancel` with no reply on an idle session (answered, nothing in flight or holding it) closes it (`cancel.idle_session_closed`), still drops pending `/at` runs and loops, and always replies ([#902](https://github.com/littlebearapps/untether/issues/902)).

**Background status ([#777](https://github.com/littlebearapps/untether/issues/777)).** Rendered by `background_status.py` over the native task map — no extra event parsing. Pre-result, the run's `ProgressEdits.background_provider` appends a `⏳ background (N)` block (`live_shown()`: every live task that holds the session open — #801 `holds_session` — except a subagent's own task while the Agent that spawned it is listed, linked via the subagent tool_use's `parent_tool_use_id` → `ClaudeTask.owner_tool_use_id`; once that agent ends, or the owner is unknown, the task gets its own row, so the panel never shows nothing while the session is held; agent rows carry elapsed · `task_progress` tokens · tool uses · current step from the progress `description`; shell/Monitor rows carry elapsed; descriptions are markdown-escaped) and the heartbeat tick repaints it. Post-result, `BackgroundStatusManager.after_turn()` runs after the run's answer and after each later turn: with live background tasks and no active status message it sends one (`notify=False`, plain text, registered in `active_progress.json`), which a 1 s poll edits at most every 30 s — sooner (≥2 s spacing) when the task set or a status changes — and finalises when the set empties. The run's end (`/cancel`, `/new`, idle/max-hold/cap close, drain, process death) finalises it with the close reason; rows still live become ⏹️ stopped. `[progress] show_background_tasks` / `background_tasks_max_rows`. Logs: `background_status.opened|finalised`.

**Wake-ack consolidation ([#785](https://github.com/littlebearapps/untether/issues/785) part 2).** With `[progress] consolidate_wake_turns` (default on) and a status message present, `_deliver_final` asks `wake_fold_decision()` before sending a wake turn's final: reasons `task_finished` / `unknown` / `scheduled_wakeup` / `monitor_event`, `ok`, no non-note action in the turn (tools, approvals, questions; thinking notes don't count and don't open a progress message), answer ≤ `FOLD_MAX_CHARS` (300) → the answer is folded, one line, in full, under the attributed task's row (`TurnEvent.detail.task_ids`) or as a 💬 note, and the status message is edited instead (accounting — cost delta, `runner.completed`, stats — still runs; a budget/outlier notice forces a normal delivery). Content decides first because the report turn often opens `unknown` before the last task's end lands; at completion a turn that left no background work running is `last_task` and breaks out (pushed) when it is a new `task_finished` (not already announced), or a `task_finished`/`unknown` turn in a batch that hasn't pushed yet; a restatement or an unnamed `unknown` no-op after the batch has pushed ("nothing new since the report") folds into the finalised status message instead, as does a late `scheduled_wakeup` no-op. When the report itself raced the task's end and folded, the restatement carries the batch's push and the earlier note is filed under the task's row. If every wake turn of a batch folded, then once its status message finalises and the session has idled 5 s (or the run ends normally), one short pushed notice (`✅ all N background tasks done`) replies to the launching prompt (`background_status.quiet_notice`). Any wake turn that is delivered as its own message while its batch has not pushed yet always pushes (`live_turn.push_promoted`), even when flagged `already_announced` — that flag can come from a finish that was only folded, or from pairing the task's end with an unrelated `unknown` ack turn that completed within 30 s before it. Up to three read-only result-collection calls (`Read` / `Glob` / `Grep`, legacy `TaskOutput`; `COLLECTION_FOLD_MAX`) don't make an ack "tools" — since CLI 2.1.277 the model `Read`s a finished task's `output_file` instead of calling `TaskOutput`. An unattributed ack note is keyed by its turn and claimed only by the task whose end was paired with that turn, never by "the latest note" ([#813](https://github.com/littlebearapps/untether/issues/813)). Unattributed notes folded while tasks were still running (e.g. "… hasn't finished") are dropped from the status message once every task has finished — an ack filed under a task row stays; a stopped or failed batch keeps them ([#985](https://github.com/littlebearapps/untether/issues/985)). An ack filed under a task row stays, but once every task of a multi-task batch is done its sentences (or clauses) saying another task "is still running" / "hasn't finished" are left out of the render (`drop_still_running_claims`, wording-based: the CLI reports each task's status, not which words of an answer are about which task; the stored ack is unchanged, and a stopped or failed batch shows it as written) ([#989](https://github.com/littlebearapps/untether/issues/989)). A finalised panel tracks each task's live-seen generation (`_tracked_generations` → `_finalised_generations`) and owns only its own batch's `(task_id, generation)` instances via `fold_target_for`, matching and crediting the reported `TurnEvent.detail["task_generations"]` (falling back to live `revived_count` for older callers): a visible report for the original generation still discharges an older quiet panel's done notice even if that task revived and finished a newer generation mid-turn, while foreign, newer-generation or mixed turns never fold onto the old panel (mixed breakouts still credit the matching panel via `note_breakout`), and `is_batch_announced` tracks unpanelled rapid pushes so a later unattributed short `unknown` no-op folds silently — or delivers silently on an oversized-panel fallback without `_promote_quiet_breakout` re-promoting it — without a second buzz or cancelling an older quiet panel's owed notice (subsequent unrelated first finishes still push). When opening a new panel fails behind an older finalised panel, `BackgroundStatusManager` also tracks genuinely pushed `(task_id, generation)` instances and pushed turn numbers (`is_unpanelled_announced`) so an unpanelled task paired only with a silently folded `unknown` turn still promotes its first meaningful completion push while genuinely pushed repeats remain deduped per reported generation and the older quiet panel's owed notice stays intact. Deferral into `pending_late_tasks` covers top-level background tasks ending unseen after the last model request in Turn 1, `followup`, `hook_rewake` (including during a quiet `#928` `no_query` turn), `#825` `task_finished`, or a revived end inside an active wake turn — not `scheduled_wakeup` or `monitor_event` turns — retained for `_LATE_TASK_CARRY_S` (120 s) so the CLI's wake turn carries its real `task_finished` heading, task id, generation and origin-turn anchor (including when the wake revives the same id before a non-empty `task-notification` reply, or when retro-attribution also names a task that finished mid-wake). Stale (>120 s) uncredited `unknown` turns, explicit human-origin turns and ambiguous missing-origin turns that revived a task are deliberately left unattributed ([#1950](https://github.com/littlebearapps/untether/issues/1950)). Off → rc12 per-turn delivery. Logs: `live_turn.fold_decision` (`decision=fold|tools|long_answer|last_task|error|not_wake`, `folded`), `background_status.folded`.

**Scheduling tools ([#925](https://github.com/littlebearapps/untether/issues/925), [#926](https://github.com/littlebearapps/untether/issues/926), 0.35.5rc20).** CLI 2.1.289 fires a `CronCreate` job between turns while stdin is open, and resurrects session-only jobs on `--resume` (findings `docs/findings/2026-10-04-claude-session-cron-resume-and-host-controls.md` F1–F4). With `[loop] own_schedule` on (default), every control-channel spawn's `initialize` carries `hooks.PreToolUse` callbacks `ut_loop_cron_create` / `ut_loop_cron_delete` (exact-name matchers, timeout 30). The CLI sends `control_request{subtype:"hook_callback"}`; the control branch intercepts those two ids before `_AUTO_APPROVE_TYPES` (every other `hook_callback` keeps the payload-blind auto-approve), `_loop_hook_decision` answers from the same line drain (`_drain_hook_callbacks`, the response payload *is* the hook output), and logs `control_response.hook_callback callback_id= decision=deny|passthrough`. CronCreate: Loop mode off (read at callback time) → deny with Loop-mode / `/at` guidance (`loop.cli_job_denied loop_mode=off`); an unattended (cron / webhook) run always reads Loop mode as off and is denied with its own text (`loop.cli_job_denied loop_mode=unattended`): a loop fire carries no trigger provenance, so it would otherwise run attended in the chat's permission mode ([#1576](https://github.com/littlebearapps/untether/issues/1576)); on → register an Untether loop (idempotent per `tool_use_id`, either order with the assistant line) and deny with the loop's token and caps; a registration error or a throwing decision also denies (fail closed). The model sees `PreToolUse:CronCreate hook error: <reason>` as an error `tool_result`, which never binds an upstream id and is never resurrected. CronDelete of a `ut_loop_` token stops that loop (`loop.cancelled reason=cron_delete`) from the assistant `tool_use` line, in either Loop mode: CLI 2.1.289 validates the job id *before* PreToolUse hooks and answers `No scheduled job with id …` itself, so the `ut_loop_cron_delete` callback never arrives for those ids (it stays as a fallback, idempotent per `tool_use_id`). Only the calling session's own loops are stopped — a token from another session or chat is refused (`loop.cron_delete_foreign_token`), and a CLI job id bound to another session's loop is left alone. Any other id passes through so the CLI deletes it natively. Due iterations close a clean-idle live session first (close reason `loop_fire`, `loop.live_session_closed_for_fire`); a long-wake entry expires `cli_fired_live` while the live session can fire the wake itself. A wake turn in a process that saw no ScheduleWakeup is a CLI cron fire (`claude.turn.native_cron_fire`, `detail.source=cron`): the session is marked cron-suppressed for 30 days (the CLI's `recurringMaxAgeMs` from 2.1.330, 7 days before; [#1376](https://github.com/littlebearapps/untether/issues/1376)) and closed at idle (`cron_suppressed`). Self-paced wake chains stop after `[loop] max_iterations` consecutive `scheduled_wakeup` turns (per process; reset by a follow-up): the pending wake no longer holds the session and it closes at idle (`wake_cap`, `claude.live_session.wake_cap`, `⏰ Self-paced wake-up limit reached` notice); the close also expires the session's pending Untether wake-up entries (`loop.expired reason=wake_cap`), so a long wake can't resume the chain later (cron loops keep their own caps). A resumed control-channel spawn of a cron-suppressed session (`loop_scheduler.cron_suppressed_until`) runs with `CLAUDE_CODE_DISABLE_CRON=1` (`claude.cron_suppressed`) and shows one `ℹ️ Claude's scheduling is off in this session` note row. `own_schedule = false` → no hooks, no wake cap, no suppression marks (rc19 behaviour).

**Follow-ups.** A queued resume job for a session whose process is live is written into that process (`live_followup.inject_live_followup` → `inject_when_idle` → `write_user_message`), queue semantics: it waits until the current turn has ended (a mid-turn write would be folded into the running turn — that is steer, [#775](https://github.com/littlebearapps/untether/issues/775)). `ThreadScheduler` offers queued jobs to the injector while the live run is in flight. No live process, a closing one, or another engine → the unchanged `--resume` path. The process only takes the follow-up while it still matches the chat: if the chat's run options changed (`/planmode`, `/model`, reasoning, `/config` toggles; compared with `spawn_run_options`) or its context now resolves to a different working directory (`/ctx set`, `/ctx clear`, a topic rebind; `cfg.runtime.resolve_run_cwd(job.context)` compared with `spawn_cwd`, the cwd the process was spawned in — [#996](https://github.com/littlebearapps/untether/issues/996)), the injector closes it once idle (close reason `options_changed`, so running background tasks get the "Settings changed" notice) and the message resumes the session in a fresh process with the new options and cwd. An idle session is checked as soon as the message is taken, beside its way to the queue, so background work under the old settings stops before the "queued" card is out, which a busy group delays by several seconds ([#1918](https://github.com/littlebearapps/untether/issues/1918)); not when another message for the session is still in line. A context that no longer resolves (unknown project, worktree error) takes the same close, and the resume reports the error. Mid-turn the close is refused and the job is offered again on the next scheduler tick. The wait can span a whole turn, so `inject_when_idle` runs the same checks again under `LiveSession.lock` just before the write (the backend's `rechecks_before_write`, the `recheck` callable from `live_followup`: cwd first, then options, then the daily gate, [#1433](https://github.com/littlebearapps/untether/issues/1433)); a change made while the job waited closes the idle session as `options_changed` and the message resumes with the new settings. A daily-gate refusal found there also closes as `options_changed` (not the budget reason); the resume path's gate then refuses the run. A hot reload of the `[claude]` settings the CLI takes at spawn (`extra_args`, `allowed_tools`, `dangerously_skip_permissions`, `permission_mode`, `model`, `fallback_model`, `use_api_billing`) is checked there too, and by an idle steer: `build_runner` records the current ones (`SPAWN_SETTINGS`), each live process keeps those it was spawned with (`spawn_settings`), and a difference closes the idle session as `options_changed`, so the message resumes with the new settings ([#1467](https://github.com/littlebearapps/untether/issues/1467)). A running turn is never closed by a reload; a mid-turn steer still folds into it. **Owning chat ([#1591](https://github.com/littlebearapps/untether/issues/1591)):** the bridge records which chat and thread last reported each session (`live_sessions.record_session_owner`, bounded at 4096); a queued job naming a session another chat (or, in a forum group or private-chat topic, another topic) owns is neither written into nor closed (`live_followup.inject_refused_other_chat`) and resumes the session as its own run once that process has exited. An unknown owner (never run through the bridge, or evicted) reads as unowned.

**Steer ([#775](https://github.com/littlebearapps/untether/issues/775)).** With follow-up mode `steer` (`/steer <text>`, bare `/steer`, `/config` → Follow-up, `[transports.telegram] followup_mode`), the Telegram loop writes a plain-text/voice prompt into the live session *immediately* (`telegram/steer.maybe_steer` → `steer_into_session` → `write_user_message`, fresh `command_uuid`, reply anchor registered) instead of queueing it. Probed on CLI 2.1.284: the CLI emits `command_lifecycle{queued}` at the write; mid-tool, `command_lifecycle{started}` follows the running tool's result **while the turn is still open** and the line is folded into that turn (one result) — `translate_claude_event` turns that into a `↪️ steer received: …` note (`detail.absorbed_command_uuid`, log `claude.live_session.injected_absorbed`), clears the line's awaiting marker and the bridge drops its anchor ([#1173](https://github.com/littlebearapps/untether/issues/1173): each folded line is absorbed on its own `started` (or `completed`) frame — at a mid-turn fold, or when a follow-up turn opens after several lines started and the turn is attributed to the last ([#1252](https://github.com/littlebearapps/untether/issues/1252)); a `cancelled` / `discarded` / `refused` line stops holding the session, logs `claude.live_session.injected_not_run` and keeps its "not run" notice); after the turn's last tool call, `started` arrives after the `result` and the line runs as the next turn (`reason=followup`, replying to the steer). `--replay-user-messages` is **not** needed (and not passed): `command_lifecycle` carries our uuid either way. **Race guard:** `steer_into_session` checks and writes under `LiveSession.lock`; the window is closed by `close_live_session` (`closing`) and by `close_steer_window` (`steer_closed`, set by the bridge the moment `/cancel`/`/new` hits an active turn), so a steer either lands before the close or falls back to the queue path — never into a pipe that is closing. A session whose chat options, working directory or hot-reloaded settings changed also falls back, idle (#996) or mid-turn ([#1824](https://github.com/littlebearapps/untether/issues/1824)): the queue path restarts it with the new ones once the turn has ended. A trigger's run is compared on permission mode and directory only (`steer_options_match`). Files, media groups, forwards and commands always queue; a pending AskUserQuestion wins; a message sent mid-turn while a plan approval waits (ExitPlanMode or a `da:` outline card, `plan_approval_pending`) queues too, `/steer` included (`plan_pending`; or `plan_approved` when it arrived before the last approval, `ClaudeStreamState.plan_approved_at`, however long the forward window, a transcription or a settings wait held it, [#1822](https://github.com/littlebearapps/untether/issues/1822)): the CLI would read it only after the Approve and act on it with no new card; a steer written before that and still unread when ExitPlanMode arrives sends the plan back once per message (`control_request.plan_sent_back`, no card), as the denial is the tool boundary where the CLI reads it; other engines, legacy mode and `live_sessions = false` fall back with a one-line notice (`steer.fallback`). A steer naming a session another chat or topic owns (`session_owned_elsewhere`, #1591) falls back too (`reason=other_chat`, notice `↪️ That session belongs to another chat or topic, so it isn't steered — queued instead.`), so it can't reach that chat's process and its permission mode. Logs: `steer.written`, `steer.fallback`, `claude.live_session.steered`, `claude.live_session.steer_window_closed`, `live_followup.anchor_absorbed`.

**Async hooks ([#812](https://github.com/littlebearapps/untether/issues/812), 0.35.5rc14).** A command hook with `async: true` or `asyncRewake: true` runs in the background after the turn's result. An `asyncRewake` hook that exits 2 wakes the model with its stderr (for example the security-guidance plugin's commit review), but the CLI **drops** a rewake that fires after stdin has closed, so an idle close used to lose those findings silently. CLI facts: [`docs/findings/2026-09-29-claude-rc14-cli-surface.md`](../../../findings/2026-09-29-claude-rc14-cli-surface.md) §A.

- *Seeing hooks.* With `--include-hook-events` (see "Subprocess invocation") the CLI emits `system/hook_started` / `hook_progress` / `hook_response`. The runner pairs `hook_started` with `hook_response` by `hook_id` (at most 256 pending; `SessionStart` / `Setup` never hold). Hook frames produce no Untether events and never touch progress rows or stall timers. In `runner.py` they don't overwrite `last_event_type` (so the #470 post-result check and auto-continue still see `result`), but they do count as liveness; their ring label is `hook:<subtype>`. `session.summary` carries `hooks_started`.
- *The hold.* `has_pending_async_hooks()` is a sibling predicate OR'd into the lifecycle's live-work check. It is deliberately not part of the task map, so hooks never appear in footers, the #777 panel, the #592 cap or `_is_clean_idle`. While an idle session has a hook still pending, stdin stays open (`claude.hook.pending_hold`, once per hold). The hold is bounded by `[watchdog] async_hook_max_hold` (default 630 s = the CLI's 600 s `asyncRewake` timeout + its 30 s exit wait; range 0–3600), counted from the *newest* unpaired hook's `hook_started` — Untether can't tell which unpaired hook is the running one, so whichever it is gets its full bound. Past that every unpaired hook expires together with one `claude.hook.hold_expired` WARN per hold (`live_hook_processes` = hook processes still alive, `pending_hooks` = unpaired candidates, distinct `hook_events`, `held_s`, `max_hold_s`), and the hold ends even if a hook process is still alive.
- *Finished hooks release early.* The CLI withholds a plain `async` hook's `hook_response` until the next turn or stdin close, even though the process exited long ago, so an unpaired `hook_started` isn't proof the hook is running. On each idle tick the lifecycle counts the CLI's live **hook processes** (`proc_diag.cli_children()` → `hook_evidence_children()`): any direct child of the CLI except Bash-tool shells; children that started more than 5 s (`HOOK_START_SLACK_S`) before the oldest unpaired hook's `hook_started` (the CLI emits that frame and only then spawns the hook, so no unpaired hook's process can be older; start times and hook frames are compared on `hook_clock()`, which keeps counting through system sleep); and children **in the CLI's own process group** that are in the session baseline (the CLI's children right after `system/init`, recorded once by `capture_cli_baseline()` as pid + start time — the MCP servers) or whose argv looks like an MCP or language server. The process-group test matters because the CLI spawns every command hook `detached` (its own process group; `test_claude_cli_schema_drift.py` checks this): a `UserPromptSubmit` hook still running at `system/init`, a baselined PID reused by a later process, or a hook whose argv happens to say `mcp` is never exempt, while an MCP server behind a non-exec'ing `sh -c` is. A `/hooks/` argv token counts, and so does a child whose argv, start time or group can't be read. The `-c` wrapper alone isn't enough: every command hook is spawned as `/bin/sh -c <command>`, but bash (macOS `/bin/sh`) and zsh exec a single command, so the security-guidance hook runs on a Mac as `bash …/sg-python.sh …` with no shell left (Linux dash keeps it). Zombies are skipped. On Linux the children come from `/proc/<pid>/task/*/children`, with a /proc parent-pid scan when the kernel has no such file; the macOS backend reads one `ps -axo pid=,ppid=,pgid=,stat=,etime=,lstart=,command=` listing. A shell or `env` wrapper that forks the CLI instead of exec'ing it is resolved to the CLI (Untether's own `env -i` wrapper execs). The decision is all-or-nothing: while **any** hook process is alive, every unpaired hook stays pending. Hook frames carry no pid, and several hooks start in the same millisecond, so a process can't be tied to a particular hook (0.35.5rc14's first per-hook binding released a still-running `asyncRewake` hook this way, and its rewake was lost). Once no hook process has been alive for 1 s, every unpaired hook has finished and is released together: `claude.hook.hold_released reason=no_hook_process`. A released hook's late response still pairs. An unreadable process table keeps the bounded hold. `close_live_session` re-checks the same way, so `/cancel` doesn't report finished hooks as killed.
- *The rewake turn.* A `hook_response` with `outcome: "error"`, `exit_code: 2` from a hook **that outlived the turn it started in** arms a 10 s hint while idle; the next turn opens as `hook_rewake` (`claude.turn.hook_rewake attributed=open`). A turn already open when the signal lands is confirmed at its result by `origin.kind == "task-notification"` (`attributed=result`); a hint the next turn didn't open on is carried into it for that check for at most 60 s (`claude.hook.rewake_hint_expired`, DEBUG). Hook frames carry no async or subagent marker, so the turn the hook started in (`PendingHook.turn`) is the discriminator ([#828](https://github.com/littlebearapps/untether/issues/828)): a background subagent's sync `PreToolUse` denial and the next turn's `UserPromptSubmit` blocker start while the parent idles, and the open turn's own sync hooks end inside it — those exit-2 responses log `claude.hook.blocking_exit` (INFO: `hook_event`, `turn_open`, `started_turn`, `held_s`, `known`) and never label a turn; `claude.hook.rewake_signal` now carries `started_turn`. Residual: a subagent's sync hook that starts just before the parent's result and answers just after it still counts (the carry bound limits it). A background subagent's own `asyncRewake` hook (e.g. security-guidance reviewing an agent's `git commit`) starts **and** ends while the parent idles, so it never outlived a turn; when such a hook exits 2 after running ≥ 1 s, `blocking_exit` logs `rewake_candidate=True` and arms a weak hint that labels only a turn opening within 3 s (`claude.turn.hook_rewake attributed=open_idle`, with `held_s` and `gap_s`; `detail.hook_started_idle`). It is never carried into the turn or used by the result-time `origin` check, and an unused one logs `claude.hook.idle_rewake_hint_expired` (DEBUG) ([#923](https://github.com/littlebearapps/untether/issues/923)). The bridge delivers it as its own **pushed** message headed `🪝 Hook feedback — <event>` (e.g. `Stop`); it is never folded into the status message, because its content is usually security findings.
- *When the bound is hit.* A close with a background hook still running gets a 35 s close grace instead of 15 s (the CLI's own 30 s `asyncRewake` exit wait + 5 s). The evidence is any of: unpaired hooks with a live hook process, a raw-argv `/hooks/` descendant scan (when hook events aren't available), or a live hook process alone (`claude.live_session.hook_process_at_close`) — inline hook commands have no `/hooks/` path. The close logs `claude.live_session.async_hook_killed` (WARN for automatic closes, INFO for `/cancel`, `/new`, drain and changed options) with `hook_count` = the live hook processes (capped by the candidates; the candidate count only when the process table is unreadable), `live_hook_processes`, the distinct `hook_events`, and the unpaired candidates' `hook_names` / `hook_ids` (marked as candidates in `note`). With no live hook process at the close nothing is logged or announced. Automatic closes also tell the user, never naming more hooks than were running: `⏳ Closing session — a background hook (Stop or UserPromptSubmit) was still running; its feedback wasn't delivered.` (two or more: `N background hooks (…) were still running; their feedback wasn't delivered.`).

Kill switch: `[watchdog] hold_for_async_hooks = false` passes no flag and holds nothing (pre-rc14 behaviour).

**Plan approvals are turn-scoped ([#383](https://github.com/littlebearapps/untether/issues/383), 0.35.5rc15).** Approving `ExitPlanMode` (or a plan-gated diff-preview tool) adds the session to `_PLAN_EXIT_APPROVED`, which skips the opt-in diff-preview gate for the rest of that reply (#283/#369). Until rc15 it was cleared only at process end, so under live sessions one approval covered every follow-up and wake turn for up to 4 h. `_open_followup_turn` now clears it at **every** turn open, whatever the reason (`claude.plan_approval.cleared reason=turn_boundary`); a mid-turn steer fold (`_absorb_injected`) is not a boundary. An unconsumed post-outline approval (`_DISCUSS_APPROVED`, the `da:` **✅ Approve Plan** button) survives exactly one boundary — `_DISCUSS_CARRY` records the first one (`claude.plan_approval.carried`) and the second clears it — so "outline → Approve Plan → go ahead" needs one tap; consuming it discards both. The ExitPlanMode approval shows **✅ Approve Plan** and, in plan / plan-auto chats, the caption *Approving lets Claude carry out this plan. It still asks before some steps, such as writing outside the project.* (also in `acceptEdits` chats, [#1878](https://github.com/littlebearapps/untether/issues/1878); `default` / `manual` chats: *Approving ends planning; Claude still asks before each action.*). The *Plan mode resumes when this reply ends, or after the background agents it starts have finished.* clause is added only when it is true — the re-arm below is on, or live sessions are off (every message respawns with `--permission-mode plan`). **Re-arm timing.** At every live turn close (whatever the outcome: ok, error, interrupted, cancelled) the runner sets `plan_rearm_pending` and writes the re-arm **before** yielding the turn-closing `CompletedEvent` / `TurnEvent(completed)` — the bridge's shielded `on_completed` and turn router run inside that yield and can hold it for up to 60 s, while a wake turn the CLI starts from an already-queued notification needs no stdin line. Follow-up injection (`inject_when_idle`) and idle steers write it again under `live.lock` immediately before the user line if it is still needed (FIFO on stdin: the CLI applies it before that line's turn; a `plan` request can't be refused on 2.1.285, so there is no ack wait). Seeing `plan` again clears `_PLAN_EXIT_APPROVED`. Residual window (probe P-6): when the notification is already queued as the result is emitted, the CLI starts the wake turn ~20 ms later, before it reads the re-arm — that turn's first model call is unplanned and its first tool call is permission-checked in plan. **Agent deferral (C4).** Running background subagents inherit the parent's live mode (probe P-3: after a re-arm a subagent's `Write` raises `can_use_tool` with `decision_reason_type:"mode"` and its next model call carries the plan reminder), so re-arming under the agents the approved reply launched would switch its workers back into planning. `_claim_plan_rearm` therefore defers while a live `local_agent` task that `holds_session` has `origin_turn == plan_exit_turn` (`_exit_turn_agents`); background Bash and Monitor tasks never defer, and agents from an earlier (planning) turn don't count. Keyed on the turn, not start time, so it can't chain: agents a later unplanned turn launches carry a later `origin_turn`, and a #801 revival re-stamps it. Bound (plan 21 D7, `_rearm_deferral`): the deferral ends when those agents are gone (`agents_done`), when none has shown activity for `post_result_bg_max_hold` (`latest_background_progress(state, task_ids)` — a `task_progress` frame, a subagent tool starting/ending, or a live subagent-owned foreground tool; `agents_idle`; `0` = no inactivity bound), or `live_session_max_s` after the plan exit (`ceiling`). `claude.permission_mode.rearm_deferred` (INFO, `reason=live_agents`, `agents`, `plan_exit_turn`, `trigger`) is logged once per boundary and `rearm_deferral_ended` (`reason`, `deferred_s`) when it lifts. It is re-checked at every turn close, on the exit-turn agent's end frame while idle (`_note_plan_deferral_task_end` → `plan_rearm_pending_reason="agents_done"` → the post-line drain writes it ahead of the wake turn the CLI starts for the finish, same residual window as P-6), by the lifecycle while idle (`_lift_idle_plan_deferral`, for `agents_idle` / `ceiling`), and before each follow-up / idle steer. A follow-up or idle steer written meanwhile is recorded in `state.unplanned_commands`, and its turn — like a wake turn opened during the deferral in a `plan` chat — carries `TurnEvent.detail["plan_deferred"] = {"agents": N}`; the bridge adds `⚠️ Not re-planned: the approved plan's background agents are still running. Plan mode resumes when they finish.` under the turn header. Holding the follow-up instead was rejected (it would re-create the #647 queue delay).

**Lifecycle** (`_live_session_lifecycle`, per run). While idle: nothing live for `post_result_limbo_grace` (60 s) → close stdin; background work still live but **quiet** for `post_result_bg_max_hold` (1800 s) → notice + close; `live_session_max_s` (4 h) from spawn → notice + close; a pending approval/ask or an injected line not yet started pauses the timers.

**Absolute cap ([#887](https://github.com/littlebearapps/untether/issues/887)).** The cap bounds the process, not the turn. When it is reached while a turn is running (or a follow-up has been written and not yet started), the close is deferred to that turn's result — logged once as `claude.live_session.abs_cap_deferred` (`turn`, `cap_s`, `grace_s`, `live_tasks`) — and the session is closed at the turn boundary (`only_if_idle`), where the transcript is complete. The deferral lasts at most `_abs_cap_turn_grace_s` (30 min, a runner knob, not a setting); a turn still running after that is closed mid-turn as before, always with a `closing` notice (`mid_turn: true`, `max_s`) even when no background task is live. Follow-ups written during the deferral are still injected and run. `stdin_closed` carries `turn_idle` (False = a turn or injected line was open at the close). When the turn the close waited for ends with async hooks still running (its `Stop` hooks), the close also waits for them — the normal #812 hook hold (released once no hook process is left, bounded by `async_hook_max_hold_s`, and still by `_abs_cap_turn_grace_s`), logged once as `claude.live_session.abs_cap_hooks_wait` — instead of killing them ([#1072](https://github.com/littlebearapps/untether/issues/1072)). On the bridge side, an `abs_cap` `closing` notice between turns is sent only after that turn's final has been handed to the transport (bounded wait, `_CLOSING_NOTICE_FINAL_WAIT_S` = 10 s; `live_session.notice_final_wait_expired` if it lapses), so it never lands above the final; a mid-turn notice is never held.

**Background hold = quiet time** ([#829](https://github.com/littlebearapps/untether/issues/829)). The hold counts from the newest background activity, not from the last turn. Activity is read from the native task map (`latest_background_progress`) and comes from:

- a turn, or a task starting or being revived (#801);
- any `task_progress` frame for a live background agent. The CLI emits one per subagent tool call, with usage rising every time; a frame for an ended task id never counts;
- a subagent-owned foreground tool (`owned_by_subagent`, not backgrounded) starting or ending. While one is live its agent counts as active, because the CLI sends no `task_progress` during a long foreground tool. The owned task registers about 3 s into the tool and ends with a `task_notification`;
- a background Bash's output file being written. The file is named in the Bash tool_result (`Output is being written to: …/tasks/<id>.output`). It's checked only when the hold would expire, off-thread, from its mtime; each `(path, mtime)` is mapped to an activity time once, so a file that has stopped changing never re-arms the hold again on later polls ([#959](https://github.com/littlebearapps/untether/issues/959)). `local_bash` has no progress frames, and Monitors never count.

A silent command (`sleep 600`) and an agent that has stopped reporting still close after the hold. Re-arms log `claude.live_session.hold_rearmed source=task_progress|agent_tool|bash_output|task_started` (the first of each idle period, then at most every 5 min); `stdin_closed` and `close_grace_expired` carry `last_progress_age_s`. Kill switch `[watchdog] bg_hold_rearm_on_progress = false` (read per spawn) restores the turn-based hold. Evidence: [`docs/findings/2026-09-30-claude-bg-agent-activity-and-eof.md`](../../../findings/2026-09-30-claude-bg-agent-activity-and-eof.md).

**Declared waits ([#872](https://github.com/littlebearapps/untether/issues/872)).** When the quiet-time hold would expire, `declared_wait_until` is checked first: a live background Bash whose tool_use carried a `timeout` **with** `run_in_background` (`bg_bash_timeouts`, any owner incl. a subagent's, never a Monitor) holds until its task start + that timeout + 60 s (`_declared_wait_grace_s`), and a pending ScheduleWakeup holds until its announced fire time + 60 s (`pending_wakeup_until`). The CLI enforces the background `timeout` itself (30 min default, 2 h max, then *"stopped after reaching its background time limit"*), and ScheduleWakeup delays are clamped to 60–3600 s, so the hold ends naturally; when a declared wait that held the session ends — its task ended, or its deadline + grace passed — the quiet-time clock (`hold_started`) restarts from that moment (`LiveSession.declared_wait_holding`; logs `claude.live_session.hold_rearmed source=declared_wait_ended`), so the wake turn the CLI is about to open, and the async `UserPromptSubmit` hook its task-notification prompt fires, get one fresh `post_result_bg_max_hold` window instead of the long-expired one (R17-01a: closed `max_hold` 0.4 s after `task.ended`, killing that hook); a task still silent past its deadline (CLI enforcement off) then closes one window later. A foreground `timeout` is not a budget (a foreground command the CLI moves to the background gets 30 min from the move and keeps the quiet-time rule). `live_session_max_s` still caps everything; while a declared wait holds, `hold_started` is not moved, so the #829 re-arm and #383 deferral are unchanged. Logs `claude.live_session.hold_extended source=bash_timeout|scheduled_wakeup task_id declared_s remaining_s since_turn_s` once per idle period per wait. Kill switch `[watchdog] bg_hold_declared_waits = false` (read per spawn) restores the rc16 rule.

**Close and quarantine.** Closing stdin makes an idle CLI exit rc=0 (graceful, nothing quarantined). Background **work ignores EOF**, agents and, since some version after 2.1.283, shell commands too (2.1.358): the CLI lets it run to completion, and then runs its wake turn with full tools ([#1877](https://github.com/littlebearapps/untether/issues/1877)).

So a close that means *stop* (`cancel`, which `/new` uses too, `options_changed`, `budget_stop`, `max_elapsed`; `_STOP_NOW_REASONS`) sends SIGINT at once when anything is live (`claude.live_session.stopping_now`, then `exited_after_sigint stopped_clean=True`). Measured on 2.1.358: gone in 0.5 to 0.7 s with rc 0, no wake turn, resumable, 7 of 7 (agents, shell commands, both). With nothing live it is still a plain EOF, but a turn that opens after it ends the grace at once. Such a turn is never delivered, however it ends. The line is the close itself: a turn whose `result` Claude wrote before it (the line's own `written_at`) was only waiting to be read, and its answer is delivered. Without `written_at` it counts as late. `budget_stop` closes before the reply that passed the budget is sent, and its notices follow that reply. If the CLI doesn't answer SIGINT within 5 s, SIGTERM follows as below.

**Limit: a change of mode reaches an open session with the next message, not before.** Until then background work and the turns it wakes keep the old mode, model and project, as the reply to `/planmode` says. The next message closes the session as above, once a running turn has ended and earlier settings and messages have been handled, which took about 8 s in one live run. Without a next message the session's normal limits apply. Send `/cancel` to stop that work now. Codex app-server applies a change the same way, and a turn it starts by itself (a goal) keeps the old mode until then too; its reply only says that the change applies from your next message. An Antigravity live session starts no turns of its own.

Any other close (`max_hold`, `abs_cap`, `drain`) over live work waits the grace: 15 s, or 35 s when a background hook is evident (#812). Untether then logs a process snapshot (`claude.live_session.close_grace_expired`: state, wchan, CPU across the grace, FDs, TCP, children with redacted cmdlines) and escalates: SIGINT (the CLI's Ctrl-C path), then SIGTERM/SIGKILL 5 s later.

The session is quarantined (`forced_teardown_after_result`) only when the close was not clean:

- a close of an idle turn with no live background work leaves a complete transcript, so it isn't quarantined even if the CLI needed a signal ([#791](https://github.com/littlebearapps/untether/issues/791));
- **#829 B2:** an Untether-initiated close (`max_hold`, `abs_cap` since [#887](https://github.com/littlebearapps/untether/issues/887), `cancel`, `new`, `drain`, `options_changed`) of a session whose turn was closed isn't quarantined when the CLI exits **rc 0 on the SIGINT**, or dies of it (-2, 130: the signal can reach it while it's already exiting after the EOF, [#1877](https://github.com/littlebearapps/untether/issues/1877)). Probed 6/6 resumable, no dangling `tool_use`. It logs `claude.live_session.exited_after_sigint stopped_clean=True`, and the decision is taken after the SIGINT wait;
- an `abs_cap` close of a turn that outlived the cap's grace (mid-turn), the `error` close, any other non-zero exit and a CLI that also ignores SIGINT (the SIGTERM path) keep the quarantine.

The #631 empty-resume recovery remains the backstop. `/cancel`, `/new` and drain/restart close idle live sessions the same way with a notice naming the stopped tasks; a turn in progress is still killed by `/cancel`. A follow-up that is written but hasn't started counts as a turn in progress ([#1732](https://github.com/littlebearapps/untether/issues/1732) `/new`, [#1765](https://github.com/littlebearapps/untether/issues/1765) `/cancel`): closing stdin would let it run until the close grace cut it off and the session was quarantined. The process is stopped at once, nothing is quarantined and the follow-up's card says it didn't run. Once a `/cancel` has begun, a message still queued isn't written into the session: it resumes as its own run. The restart drain doesn't close such a session until that follow-up's turn has ended. Probed on CLI 2.1.358: SIGTERM 0–1 s after the write, then `--resume`, kept the context 6 of 6 times. If the answer before it was still being sent, its lines are unread at the stop: Untether looks through them, and once Claude has produced anything on the follow-up its card says `cancelled` instead of "never ran" ([#1923](https://github.com/littlebearapps/untether/issues/1923)). The CLI's `command_lifecycle` `started` alone doesn't count: it comes within 5 ms of the write, about a second before the model's first output (2.1.358).

**Notices.** The `closing` notice never promises "reply to continue". Examples: `⏳ Closing session — 2 background tasks still running with no progress for 30 min: A, B. Stopping them.`, `⏹ Stopping 1 background task: A.`, `⏳ Untether is restarting — stopping …`. Once the process has gone, the lifecycle emits one `closed` event (`{"reason", "quarantined", "tasks"}`, logged as `claude.live_session.closed`). If the closing notice named tasks, the bridge follows it with one silent line:

- not quarantined: `↩️ Reply to continue in the same session.`, after `/cancel` and `/new` as `⏹ Stopped. ↩️ Reply to continue in the same session.` ([#1877](https://github.com/littlebearapps/untether/issues/1877));
- quarantined: `⚠️ The session didn't stop cleanly, so your next message starts a fresh session (Claude won't remember this run). Partial work may be left in the working tree.`

After `options_changed` only the warning is sent, because the queued message already resumes.

**Time-limit notices ([#887](https://github.com/littlebearapps/untether/issues/887)).** The bridge subscribes to a session's notices when the session starts, but until the first result it passes only `abs_cap` ones, so a first turn cut short at the cap is announced too: `⏳ Closing session — it reached the session time limit (4 h) and the turn in progress didn't finish in time. Stopping it.`, then the turn's error final, then the continue / fresh-session line. The error final's hint comes from `_run_error_hint`: for an `abs_cap` close it says Untether closed the session at its time limit and that Claude Code did not archive or expire it, whatever the CLI's last words were; the #228 "could not be loaded … send /new" hint for `error_during_execution` is shown only when the result reports no turns.

**Unexpected exit while idle ([#1001](https://github.com/littlebearapps/untether/issues/1001)).** When the CLI of an idle live session exits without a close by Untether — killed from outside (`kill`, the OOM killer, `systemd-oomd`) or crashing between turns — `run_impl` reports it once the exit code is known (`_note_live_session_death`). It applies only when no close reason is set, no turn is open (an interrupted turn already gets its error final, #806), Untether isn't shutting down (the drain notice covers a restart), and the exit was non-zero or took background tasks with it; a clean rc 0 exit with nothing running stays the silent #820 `reader_done`. The tasks it took down are those still live in the map (SIGKILL: the CLI said nothing) plus those ended unsuccessfully in the last 10 s (`_DEATH_TASK_WINDOW_S`: on SIGTERM the CLI ends its tasks itself, as `failed`, and exits 143). They are marked `stopped`, `state.live_exit_cause` is set (`external_signal` for `-N` / `128+N`, `crash` for another non-zero rc, `exited` for rc 0 with work still live), and the WARN `claude.live_session.died_unexpectedly` logs `rc`, `signal`, `signal_name`, `exit_cause`, `live_tasks`, `task_ids`, `idle_s`, `last_progress_age_s`, `age_s` and `quarantined`. Listeners get one `died` event; the bridge re-finalises the background status message under the `died` reason (`⏹️ background tasks ended · 2 stopped (session ended unexpectedly)`, even when the poll had already finalised it with ❌ rows) and sends one pushed notice replying to the message that launched the work, e.g. `⚠️ The Claude session ended unexpectedly (terminated by SIGTERM / exit 143) — 2 background tasks were stopped: A, B.` followed by the #829 continue/fresh-session line. `session.summary` then logs `ok=False` with `exit_cause`. OOM kills are not told apart from other SIGKILLs.

**Resume guard.** On `--resume` of a session whose previous process ended with background work still live, the CLI replays `task_notification{stopped}` and answers it with a 0-turn result before running the real turn. That result is absorbed (`claude.resume_guard.absorbed`), not delivered — no empty-resume quarantine or resend. When the previous turn was killed with several background tasks queued (e.g. agents and a background shell), the CLI answers the extra notifications together with empty no-query results (`num_turns: 0`, no text, `origin.kind: "task-notification"`) before it runs the user's message. Those are absorbed too, however many arrive (`claude.resume_guard.absorbed no_query=True`), so the live session keeps its context and delivers the real turn's answer ([#1449](https://github.com/littlebearapps/untether/issues/1449)). A 0-turn result without that `origin` after the one stopped replay is still the [#596](https://github.com/littlebearapps/untether/issues/596) empty resume.

**Cost.** `total_cost_usd` is cumulative per session (also across `--resume`); the bridge records per-turn deltas via `session_costs.json` ([#778](https://github.com/littlebearapps/untether/issues/778)). `total_cost_usd` counts subagent requests too, with no per-agent breakdown, so a turn's delta includes **all** background-agent spend since the previous result — an 18 s wake ack can carry the cost of ten planning agents. Each result therefore carries `usage["background"]` (`_background_usage`: backgrounded `local_agent` tasks, top-level or nested, that are live or ended / showed activity since the previous result — `agents`, `agents_live`, `agents_ended`, `task_ids` (≤ 10), `since_s`; absent when none), `cost.turn_delta` and `cost.run_outlier` log `bg_agents` (0 when none, Claude only), `bg_agents_live`, `bg_agents_ended`, `bg_task_ids`, the 💸 outlier notice adds `— includes spend by N background agents since the previous reply` and the 💰 footer `· incl. N bg agents`. The figure is labelled, not split — true per-agent attribution is [#877](https://github.com/littlebearapps/untether/issues/877) (v0.36.2). Known under-label: the first result of a **resumed** process spans the previous process's spend but starts with a fresh task map (`since_s` null), so agent spend before the restart is unlabelled ([#821](https://github.com/littlebearapps/untether/issues/821)).

**Kill switch:** `[watchdog] live_sessions = false` restores the pre-rc11 "stop at the first result" behaviour. Legacy `-p` mode (no permission mode) is always single-result.

Logs: `claude.turn.started|completed`, `live_turn.started|interrupted`, `claude.live_session.stdin_closed` (reason `idle_no_tasks|max_hold|abs_cap|cancel|drain|options_changed|plan_rearm_failed|error|budget_stop|loop_fire|wake_cap|cron_suppressed`), `claude.live_session.injected|inject_unavailable|injected_turn_timeout|followup_not_run|close_grace_expired|exited_after_sigint|forced_teardown`, `claude.live_session.followup_requeued|followup_settle_timeout` (INFO, #921: at run end the sweep waits up to 2 s for a follow-up whose write is still in flight; `followup_requeued` = it fell back to the resume path and runs next, so no "send it again" notice; `followup_settle_timeout` carries `live_owner_present`, and is only a finding when that is `false`), `claude.live_session.hold_extended` (#872), `claude.live_session.context_changed` (#996: `source` = scheduler / steer, `spawn_cwd`, `cwd`; the scheduler path adds `resolve_error` and `closed` and logs at INFO only when it closed the session, DEBUG while a turn is still open), `claude.live_session.lifecycle_exited` (`reason` = how the session ended — `exited_after_close` / `sigint` / `sigterm` / `sigkill` after a close, `reader_done` when the CLI ended on its own, `cancelled` only for a cancellation while the CLI was still running — plus `close_reason`; [#820](https://github.com/littlebearapps/untether/issues/820)), `claude.live_session.died_unexpectedly` (#1001), `background_status.refinalised` (#1001), `cost.turn_delta`, `cost.baseline_unknown`; `claude.hook.pending_hold|hold_released|hold_expired|rewake_signal|blocking_exit|idle_rewake_hint_expired|cancelled`, `claude.turn.hook_rewake`, `claude.turn.no_query` and `live_turn.no_query_dropped` (#928; every live `claude.turn.completed` carries `origin_kind`), `claude.live_session.async_hook_killed`, `live_turn.cancelled`, `approval_surface.sent|retired|send_failed` (a background agent's approval request while idle, [#929](https://github.com/littlebearapps/untether/issues/929)); `session.summary` carries `followup_turns`, `hooks_started`, `no_query_results`, `exit_cause` (only after an unexpected exit, #1001, with `ok=False`) and `peak_live_idle_seconds` (live-idle holds are kept out of `peak_idle_seconds`, and the stall monitor stays silent while live-idle — [#787](https://github.com/littlebearapps/untether/issues/787)). `peak_live_idle_seconds` measures only the idle gaps between turns: the run feeds each `TurnEvent` boundary to its `ProgressEdits`, so an active follow-up or wake turn no longer counts as idle ([#811](https://github.com/littlebearapps/untether/issues/811)).

---

## Code changes (by file)

### 1) New file: `src/untether/runners/claude.py`

#### Backend export

Expose a module-level `BACKEND = EngineBackend(...)` (from `untether.backends`).
Untether auto-discovers runners by importing `untether.runners.*` and looking for
`BACKEND`.

`BACKEND` should provide:

* Engine id: `"claude"`
* `install_cmd`:
  * Install command for `claude` (used by onboarding when missing on PATH).
  * Error message should include official install options and “run `claude` once to authenticate”.

    * Install methods include install scripts, Homebrew, and npm. ([Claude Code][4])
    * Agent SDK / CLI can use Claude Code authentication from running `claude`, or API key auth. ([Claude Code][5])

* `build_runner()` should parse `[claude]` config and instantiate `ClaudeRunner`.

#### Runner implementation

Implement a new `Runner`:

#### Public API

* `engine: EngineId = "claude"`
* `format_resume(token) -> str`: returns `` `claude --resume {token}` ``
* `extract_resume(text) -> ResumeToken | None`: parse last match of `--resume/-r`
* `is_resume_line(line) -> bool`: matches the above patterns
* `run(prompt, resume)` async generator of `UntetherEvent`

#### Subprocess invocation

Core invocation (non-interactive):

* `claude -p --output-format stream-json --input-format stream-json --verbose` ([Claude Code][1])
  * `--verbose` overrides config and is required for full stream-json output.
  * `--input-format stream-json` enables JSON input on stdin.

Core invocation (permission mode):

* `claude --output-format stream-json --input-format stream-json --verbose --permission-mode <mode> --permission-prompt-tool stdio`
  * No `-p` flag — prompt is sent via stdin as a JSON user message.
  * `--permission-prompt-tool stdio` enables the bidirectional control channel.
* `--include-hook-events` (0.35.5rc14+, [#812](https://github.com/littlebearapps/untether/issues/812)) is added when `[watchdog] hold_for_async_hooks` is on **and** the installed CLI lists it in `claude --help`. The help probe runs once per binary path + mtime (a CLI upgrade re-probes) and is logged as `claude.hook_events.probe` (`supported`, `probe_ok`); an unresolvable binary or a failed probe means the flag is not passed.

Resume:

* add `--resume=<session_id>` if resuming; for `/continue` too, with the id of the conversation that has the newest message in the run directory ([#1936](https://github.com/littlebearapps/untether/issues/1936); `--continue` only when there is none). ([Claude Code][1])

Model:

* add `--model=<name>` if configured. ([Claude Code][1])

Effort (reasoning depth):

* add `--effort <level>` if a reasoning override is set (low/medium/high/xhigh/max).

Permissions:

* add `--allowedTools "<rules>"` (comma-joined) — `allowed_tools` or the `Bash,Read,Edit,Write` default — except in prompting modes, where only an explicit `allowed_tools` is sent ([#749](https://github.com/littlebearapps/untether/issues/749)), and in `auto`, where the default shrinks to `Read` ([#1577](https://github.com/littlebearapps/untether/issues/1577); see "Permission modes"). ([Claude Code][1])
* add `--dangerously-skip-permissions` only if `dangerously_skip_permissions = true` (high risk; it overrides the permission mode), and never on a webhook run ([#1142](https://github.com/littlebearapps/untether/issues/1142)).

Prompt passing:

* Legacy `-p` path (no permission mode): pass the prompt as the final positional argument after `--`. This also protects prompts that begin with `-`. ([Claude Code][1])
* Control-channel path (a permission mode is set): no `--` and no positional prompt. Untether writes an `initialize` control request and then the prompt as a stream-json `user` message on stdin.

Other flags:

* `extra_args` are inserted right after the stream-json I/O flags, before resume / model / effort / allowlist / permission flags, so they can never displace the prompt. Flags Untether manages, and the approval bypasses, are refused at config load ([#209](https://github.com/littlebearapps/untether/issues/209)). `tests/test_claude_cli_schema_drift.py` classifies every long flag in the installed CLI's `--help` (`CLAUDE_FLAGS_CLASSIFIED_2_1_301`, re-snapshotted on CLI 2.1.301, [#1156](https://github.com/littlebearapps/untether/issues/1156); 2.1.346 added `--allow-account-switch`, refused, [#1639](https://github.com/littlebearapps/untether/issues/1639)), so a new flag fails the suite until it is classified. Flags that left `--help` but are still parsed (`--permission-prompt-tool`, and `--client-data-url` since 2.1.301) stay classified and are pinned in `_209_HIDDEN`, whose test fails once the parser drops one.

#### Stream parsing

In stream-json mode, Claude Code emits newline-delimited JSON objects. ([Claude Code][1])

Per the official Agent SDK TypeScript reference, message types include:

* `system` with `subtype: 'init'` and fields like `session_id`, `cwd`, `tools`, `model`, `permissionMode`, `output_style`. ([Claude Code][3])
* `assistant` / `user` messages with Anthropic SDK message objects. ([Claude Code][3])
* final `result` message with:

  * `subtype: 'success'` or `'error'`,
  * `is_error`, `result` (string on success),
  * `usage`, `total_cost_usd`,
  * `duration_ms`, `duration_api_ms`, `num_turns`,
  * `structured_output` (optional). ([Claude Code][3])

  Note: upstream Claude Code CLI may also emit `error` and `permission_denials`,
  but these are **not captured** by Untether's `StreamResultMessage` schema
  (msgspec silently ignores unknown fields). `terminal_reason`, `origin`,
  `stop_reason` (0.35.5rc14, [#806](https://github.com/littlebearapps/untether/issues/806) / [#812](https://github.com/littlebearapps/untether/issues/812))
  and `modelUsage` (0.35.5rc15, read for the context window,
  [#819](https://github.com/littlebearapps/untether/issues/819)) are decoded.

Untether should:

* Parse each line as JSON and continue on errors. Claude emits no Untether event for a bad line: invalid JSON is logged by the base runner (`jsonl.parse.invalid`), and a line that is valid JSON but doesn't match the schema logs WARN `jsonl.msgspec.invalid` and is dropped.
* Prefer stdout for JSON; log stderr separately (do not merge).
* Treat unknown top-level fields (e.g., `parent_tool_use_id`) as optional metadata and ignore them unless needed.

#### Mapping to Untether events

**StartedEvent**

* Emit upon first `system/init` message:

  * `resume = ResumeToken(engine="claude", value=session_id)`
    (treat `session_id` as opaque; do not validate as UUID)
  * `title = model` (or user-specified config title; default `"claude"`)
  * `meta` includes whichever of `cwd`, `model`, `tools`, `permissionMode`, `output_style`, `apiKeySource` and `mcp_servers` the init carries, plus `effort` when a reasoning override is set. `model` and `permissionMode` are used for the `🏷` footer line on final messages.

**Action events (progress)**
The core useful progress comes from tool usage.

Claude Code tools list is documented (Bash/Edit/Write/WebSearch/WebFetch/TodoWrite/Task/etc.). ([Claude Code][2])

Strategy:

* When you see an **assistant message** with a content block `type: "tool_use"`:

  * Emit `ActionEvent(phase="started")` with:

    * `action.id = tool_use.id`
    * `action.kind` based on tool name (complete mapping):

      * `Bash` → `command`
      * `Edit`/`Write`/`MultiEdit`/`NotebookEdit` → `file_change` (best-effort path extraction)
      * `Read` → `tool`
      * `Glob`/`Grep` → `tool`
      * `WebSearch`/`WebFetch` → `web_search`
      * `TodoWrite`/`TodoRead` → `note`
      * `AskUserQuestion` → `note`
      * `Task`/`Agent` → `subagent` (title: `description`, else `prompt`)
      * `KillShell` → `command`
      * otherwise → `tool`

      The shared mapping lives in `runners/tool_actions.py` (`tool_kind_and_title`). `server_tool_use` blocks are translated the same way as `tool_use`, and `advisor_tool_result` the same way as `tool_result` ([#489](https://github.com/littlebearapps/untether/issues/489)).
    * `action.title`:

      * Bash: use `input.command` if present
      * Read/Write/Edit/NotebookEdit: use file path (best-effort; field may be `file_path` or `path`)
      * Glob/Grep: use pattern
      * WebSearch: use query
      * WebFetch: use URL
      * TodoWrite/TodoRead: short summary (e.g., “update todos”)
      * AskUserQuestion: short summary (e.g., “ask user”)
      * otherwise: tool name
    * `detail` includes a compacted copy of input (or a safe summary).

* When you see a **user message** with a content block `type: "tool_result"`:

  * Emit `ActionEvent(phase="completed")` for `tool_use_id`
  * `ok = not is_error`
  * `content` may be a string or an array of content blocks; normalise to a string for summaries
  * `detail` includes a small summary (char count / first line / “(truncated)”)

This mirrors CodexRunner’s “started → completed” item tracking and renders well in the existing `ProgressTracker` / `MarkdownFormatter` pipeline.

**CompletedEvent**

* Emit on `result` message:

  * `ok = (is_error == false)` (treat `is_error` as authoritative; `subtype` is informational)
  * `answer = result` on success (falling back to the last assistant text, with an approved `📋 Plan (approved)` body prepended when the answer is brief, #508/#793); on error, `error` comes from `_extract_error` (the result text or subtype, a diagnostic line — session, new/resumed, turns, cost — and the #438 stream-idle classification; on a resumed run the cost is this run's share plus a labelled `session cost:`, and figures with no earlier total are labelled `session cost:` / `session api:`, [#889](https://github.com/littlebearapps/untether/issues/889))
  * `usage` attach:

    * `total_cost_usd`, `duration_ms`, `duration_api_ms`, `num_turns`, `subtype` and the raw `usage` object ([Claude Code][3]); plus `safeguard` (#814), `terminal_reason` (#806), `context` and `compaction` (#819) when they apply. `modelUsage` is read for the context window only, not attached.
  * Always include `resume` (same session_id).
* Emit exactly one completed event per run. With live sessions off (or on the legacy `-p` path), ignore any
  trailing JSON lines (do not emit a second completion); with live sessions on, later results close `TurnEvent` segments instead (see "Live sessions").
* We do not use an idle-timeout completion; completion is driven by Claude Code’s
  `result` event or process exit handling.

**Permission denials**
Not implemented: `result.permission_denials` is not decoded and no warning actions are emitted for it. The original v0.3.0 proposal was to emit warning ActionEvent(s) *before* CompletedEvent (CompletedEvent must be final):

* kind: `warning`
* title: “permission denied: <tool_name>”
  This preserves the “warnings before started/completed” ordering principle Untether already tests for CodexRunner.

#### Session serialisation / locks

Must match Untether runner contract:

* Lock key: `claude:<session_id>` (string) in a `WeakValueDictionary` of `anyio.Semaphore(1)` (`SessionLockMixin.lock_for` in `runner.py`).
* When resuming:

  * acquire lock before spawning subprocess.
  * a `/continue` token carries no session id, so it is treated like a new run and locks the id named by its first `StartedEvent` ([#817](https://github.com/littlebearapps/untether/issues/817)). Because that lock comes after the spawn, a Claude `/continue` first finds the conversation to resume, waits until no live session holds it and takes its lock itself (`claim_session`, [#1931](https://github.com/littlebearapps/untether/issues/1931); a run that is only starting has no live session yet, but has the lock; prepared again in a stricter mode, [#1915](https://github.com/littlebearapps/untether/issues/1915), it stays with that conversation, also if another one is the newest by then) ([#1884](https://github.com/littlebearapps/untether/issues/1884), [#1936](https://github.com/littlebearapps/untether/issues/1936): the transcript in `<config dir>/projects/<folder>/` whose last user or assistant message is the newest; not the newest file, since the CLI writes closing records to it as it exits; a conversation stays in the folder it was started in, also when it is resumed from another one, checked on 2.1.358). Other sessions in the directory stay open; only when no conversation is found does this apply to every live session spawned there. A live session in the way: a clean-idle one is closed (reason `continue`, a clean stop) and waited for (INFO `claude.live_session.continue_wait`); a busy one (a turn, background work or a pending approval) refuses the `/continue` at once, before anything spawns, with `⏳ A Claude run is still active in this project. Let it finish (or /cancel it), then send /continue again.` (pre-spawn block `continue_busy`, INFO `claude.live_session.continue_refused_busy`). If the first message of the new process still names a session another run of ours holds, that process is killed at once with the same notice, before anything is registered for it (WARNING `claude.live_session.continue_clash`). Every `/continue` job shares one scheduler key (`claude:`), so one sent while a live `/continue` run is open queues behind it instead; each time the scheduler offers it to the injector (`inject_live_followup`), a clean-idle session that holds that conversation is closed at once (reason `continue`, INFO `claude.live_session.continue_closed`), so it runs as soon as that process exits rather than after the idle timer. Otherwise the new process would take over the live session's registries and then block on its lock ([#1275](https://github.com/littlebearapps/untether/issues/1275)).
* When starting a new session:

  * you don’t know session_id until `system/init`, so:

    * spawn process,
    * wait until the **first** `system/init`,
    * acquire lock for that session id **before** yielding StartedEvent,
    * then continue yielding.

This mirrors CodexRunner’s correct behaviour and ensures “new run + resume run” serialise once the session is known.
Only the **first** `system/init` produces the `StartedEvent` and the lock. Later
`init` events are normal — a manual `/compact` and live-session turns re-emit
one — and never re-lock or re-emit `started` (in a live session a later `init`
can open a follow-up turn; see "Live sessions").

#### Cancellation / termination

Reuse the existing subprocess lifecycle pattern (like `CodexRunner.manage_subprocess`):

* Kill the process group on cancellation
* Drain stderr concurrently (log-only)
* Ensure locks release in `finally`

**A prompt cancelled before Claude finished it** ([#1930](https://github.com/littlebearapps/untether/issues/1930)). Claude Code saves a prompt before the
model sees it. If the run is stopped, the next prompt may carry it out as well: before any answer in 5 of 24 tries, and
between the steps of a longer request in 2 of 6, where Claude went on with the remaining steps (2.1.358). What Claude
meant to do once a background task had ended comes back too (*when it finishes or stops, create the file*: 3 of 3),
because the CLI reports the stopped task at the next start. So when a run ends by `/cancel`, `/new` or a trigger's time
limit with a turn that hasn't finished, or with background work still live, Untether remembers the conversation in
`claude_cancelled.json` beside `untether.toml`, and the next prompt there starts with `CANCELLED_PROMPT_NOTE` (with it: 0
of 5, 0 of 10 and 0 of 3). The note says that what is already done stays done, and Claude still names it rightly when
asked; *continue* picks the work up again. The mark goes once Claude has started on that prompt. It survives a restart, a
resume line and `/continue`; a prompt that starts with `/` goes out as it is and leaves the mark. A restart of Untether
marks nothing. Log events: `claude.cancelled_prompt.marked` and `.noted`.

## Documentation updates

### README

Add a “Claude Code engine” section that covers:

* Installation (install script / brew / npm). ([Claude Code][4])
* Authentication:

  * run `claude` once and follow prompts, or use API key auth (Agent SDK docs mention `ANTHROPIC_API_KEY`). ([Claude Code][5])
* Non-interactive permission caveat + how to configure:

  * settings allow/deny rules,
  * or `--allowedTools` / `[claude].allowed_tools`. ([Claude Code][2])
* Resume format: `` `claude --resume <id>` ``.

### `docs/developing.md`

Extend “Adding a Runner” with:

* “ClaudeRunner parses Agent SDK stream-json output”
* Mention key message types and the init/result messages.

---

## Test plan

Mirror the existing `CodexRunner` tests patterns.

### New tests: `tests/test_claude_runner.py`

1. **Contract & locking**

* `test_run_serializes_same_session` (stub `run_impl` like Codex tests)
* `test_run_allows_parallel_new_sessions`
* `test_run_serializes_new_session_after_session_is_known`:

  * Provide a fake `claude` executable in tmp_path that:

    * prints system/init with session_id,
    * then waits on a file gate,
    * a second invocation with `--resume` writes a marker file and exits,
    * assert the resume invocation doesn’t run until gate opens.

2. **Resume parsing**

* `format_resume` returns `claude --resume <id>`
* `extract_resume` handles both `--resume` and `-r`

3. **Translation / event ordering**

* Fake `claude` outputs:

  * system/init
  * assistant tool_use (Bash)
  * user tool_result
  * result success with `result: "ok"`
* Assert Untether yields:

  * StartedEvent
  * ActionEvent started
  * ActionEvent completed
  * CompletedEvent(ok=True, answer="ok")

4. **Failure modes**

* `result` subtype error with `errors: [...]`:

  * CompletedEvent(ok=False)
* permission_denials exist:

  * warning ActionEvent(s) emitted before CompletedEvent

5. **Cancellation**

* Stub `claude` that sleeps; ensure cancellation kills it (pattern already used for codex subprocess cancellation tests).

---

## Implementation checklist

* [x] Export `BACKEND = EngineBackend(...)` from `src/untether/runners/claude.py`.
* [x] Add `src/untether/runners/claude.py` implementing the `Runner` protocol.
* [x] Add tests + stub executable fixtures.
* [x] Update README and developing docs.
* [ ] Run full test suite before release.

---

## Interactive enhancements (v0.4.0+)

### AskUserQuestion support

When Claude Code calls `AskUserQuestion`, the control request is intercepted and shown in Telegram. The question text is extracted from the tool input (supports both `{"question": "..."}` and `{"questions": [{"question": "..."}]}` formats).

Flow:
1. Claude Code emits `control_request` with `tool_name: "AskUserQuestion"`
2. Runner registers in `_PENDING_ASK_REQUESTS[request_id] = (channel_id, question_text)` (channel-scoped, so one chat can't answer another's question)
3. Telegram shows the question (`❓ Question 1 of N: …` for several). When it has `options`, the Approve/Deny row is replaced by up to four option buttons (`aq:opt:<i>:q<n>:<request_id>`) plus **Other (type reply)** (`aq:other:q<n>:<request_id>`; the request id makes a tap answer its own request, [#1274](https://github.com/littlebearapps/untether/issues/1274), and `q<n>`, the question's index, its own question, [#1817](https://github.com/littlebearapps/untether/issues/1817)), driven by an `AskQuestionState` flow; without options the Approve/Deny buttons stay
4. Option taps advance the flow question by question; when every question is answered, `answer_ask_question_with_options()` approves the request with `updatedInput.answers` set to the collected answers
5. A typed reply → `telegram/loop.py`. With several questions, or after **Other**, `take_typed_answer()` records it for the current question and sends the next one, then step 4 ([#1818](https://github.com/littlebearapps/untether/issues/1818)). For one question it intercepts via `get_pending_ask_request(channel_id)`, and `answer_ask_question()` sends a deny response (`write_control_response(..., approved=False, deny_message="The user answered...")`, wire `{"behavior":"deny","message":…}`) — the answer is in the denial message so Claude Code reads it and continues. `/steer` and `/queue` text, a message that starts with a directive and a reply to another session are never taken as an answer ([#1827](https://github.com/littlebearapps/untether/issues/1827))

The question text is HTML-escaped for Telegram (#713), and late or racing taps on an answered flow toast `Already answered` (#698/#710/#715).

### Diff preview in tool approvals

When a tool requiring approval (Edit/Write/Bash) goes through the control request path, `format_diff_preview()` (`interactive/preview.py`, #960) generates a compact preview:
- **Edit**: shows removed (`-`) and added (`+`) lines (up to 4 each, truncated to 60 chars), headed by `📝 <path>`
- **Write**: shows first 8 lines of new content as `+` lines, headed by `📝 <path>`
- **Bash**: `format_command_preview()` (as Codex cards, #963): the command prefixed with `$`, cut past 1,000 chars with `…(N more characters not shown)`, plus a ⚠️ line for `dangerouslyDisableSandbox`

Every other tool except `ExitPlanMode` / `AskUserQuestion` gets `format_input_preview()`: a fenced `json` dump of the input (deliberately unredacted: the approver sees what Approve runs), cut past 600 chars with the same line, shown even with the diff preview off (Approve sends the whole input back); Edit/Write get it whenever no diff was rendered. Characters are escaped before the cut, so the stated count holds and a zero-width flood can't push the card past `trim_body`. A rescued card (`orphan_approvals`) gets the same text through the snapshot's `input_details`. `inline_code()`, the fenced blocks, the `tool:` line and the reason line show Unicode `Cf` characters (bidi controls, zero-width spaces) as `\uXXXX` ([#1586](https://github.com/littlebearapps/untether/issues/1586)).

Edit and Write previews are a fenced `diff` block whose fence is longer than any backtick run in the content, so `+` lines are no longer rendered as Markdown list items (shown as removed) and the block can't close early ([#855](https://github.com/littlebearapps/untether/issues/855)).

The preview is appended to the `warning_text` in the progress message. Only applies to tools that go through `ControlRequest` (not auto-approved tools).

### Cost tracking and budget

`runner_bridge.py` calls `_check_cost_budget()` after each `CompletedEvent` to compare run cost against configured budgets (`[cost_budget]` in `untether.toml`). Budget alerts are shown in the progress footer. The cost checked is the run's own spend: Claude's `total_cost_usd` is cumulative per session, so the bridge uses the delta against the last total stored in `session_costs.json` (per turn in a live session, [#778](https://github.com/littlebearapps/untether/issues/778)). A single run above `[cost_budget] warn_run_above_usd` (default $20) also logs `cost.run_outlier` even with no budget configured ([#702](https://github.com/littlebearapps/untether/issues/702)). With `auto_cancel` effective (**Stop at limit**, [#896](https://github.com/littlebearapps/untether/issues/896)), `budget_gate.py` refuses new runs once the daily total reaches `max_cost_per_day` (attended runs get a one-shot `Run anyway` button), and a reply whose cumulative run spend passes `max_cost_per_run` ends the live session after delivery (`cost_budget.run_stopped`, close reason `budget_stop`) — at the turn boundary, never mid-turn.

`cost_tracker.py` provides:
- `CostBudget` — per-run and daily budget thresholds with configurable warning percentage
- `CostAlert` — alert levels: info, warning, critical, exceeded
- `record_run_cost()` / `get_daily_cost()` — daily accumulation with midnight reset, persisted to `daily_cost.json` beside the config so a restart keeps the day's total (`init_daily_cost()`, [#898](https://github.com/littlebearapps/untether/issues/898))

### Session export

`commands/export.py` records session events during runs via `record_session_event()` and `record_session_usage()`. Once more than 20 sessions are stored, the least recently active are dropped, except any still running and each chat's latest per engine; the latest ones are capped at 100, and a running one is never dropped ([#1789](https://github.com/littlebearapps/untether/issues/1789)). `/export` outputs markdown; `/export json` outputs structured JSON.

[1]: https://code.claude.com/docs/en/headless "Run Claude Code programmatically - Claude Code Docs"
[2]: https://code.claude.com/docs/en/settings "Claude Code settings - Claude Code Docs"
[3]: https://code.claude.com/docs/en/sdk/sdk-typescript "Agent SDK reference - TypeScript - Claude Docs"
[4]: https://code.claude.com/docs/en/quickstart "Quickstart - Claude Code Docs"
[5]: https://platform.claude.com/docs/en/agent-sdk/quickstart "Quickstart - Claude Docs"

## Native vs custom register

The record required by `.claude/rules/runner-development.md` → "Native-first". Audited 2026-10-11 against CLI 2.1.296
and the Agent SDK docs (Python 0.2.165); a docs comparison, not live-tested. Re-check a row before relying on it.

**Custom where a native equivalent exists (migrate when touched, each needs an issue and a dev-bot run):**

| Untether feature | Custom today | Native | Catch |
|---|---|---|---|
| `max_cost_per_run` | checked after a result is delivered | `--max-budget-usd` → result `error_max_budget_usd` | client-side estimate, can overshoot; spend restored on resume isn't counted. Works on the control-channel spawn despite "(only works with --print)" (probe 8, below) |
| Preamble | prepended to the user prompt | `--append-system-prompt[-file]` | fixed at process start |
| `% ctx` | derived from `usage` + `context_windows.json` | `get_context_usage` request | `detail:"full"` (the default) makes token-counting API calls; `detail:"summary"` answers from the last response's usage and local estimates (CLI 2.1.328 schema, #1124) |
| `/cancel` of a running turn with no approval pending | SIGINT / SIGTERM | `interrupt` request (session survives) | the interrupted turn's messages must be drained. With an approval or question pending, `/cancel` already sends `interrupt` first ([#845](https://github.com/littlebearapps/untether/issues/845), 2026-11-22, CLI 2.1.330: cancel frame + `aborted_tools` result in ~40 ms, no model call; falls back to this path after 5 s) |
| `/model` on a live session | close and resume with `--model=<id>` | `set_model` request (`model` omitted = back to the CLI's default) | not live-tested. On 2.1.296 a resume without `--model` keeps the session's last model and `--model` on resume switches it (probed 2026-10-11), so after `/model clear` with no `[claude] model` the session keeps its model until `/new` ([#998](https://github.com/littlebearapps/untether/issues/998)) |
| Steer / queue | own steer window, no `priority` sent | user-message `priority` (`now` / `next` / `later`) | documented for TypeScript only, but the CLI's stdin user-message schema accepts it (2.1.328, #1124); not live-tested |
| `/export` | Untether's recorded events | the CLI's session transcript | no export API |
| Stopping one background task | not offered | `stop_task` request | works headless over stream-json for agents and shell commands (2.1.358, 2026-12-27, [#1877](https://github.com/littlebearapps/untether/issues/1877)): killed within 10 ms, `task_notification{stopped}`, a `success` response |
| Stopping all background work at `/cancel` ([#1877](https://github.com/littlebearapps/untether/issues/1877)) | SIGINT, then the usual escalation | `stop_task` per task, then EOF | `stop_task` always starts a wake turn with full tools, also with stdin closed in the same moment: 3 of 3 wrote the file the prompt asked for after "stopped". No option turns that turn off. SIGINT started none in 7 of 7. Retire when a task can be stopped without a turn |
| Plan file guard ([#1913](https://github.com/littlebearapps/untether/issues/1913)) | `plan_written` / `plan_shown`: the plan as Claude left it, compared with the file at the request, at a late result and at Approve | none for the check. The request carries `plan` and `planFilePath`; `tool_use_result` reports each Write and Edit (used) | checked on 2.1.358, 2026-12-30: the CLI reads the file again at the approval and carries out whatever it holds, and `plan` in the request already has a change made before it. Retire when the approval names the text it is for |
| Ending a turn that outlives the session time limit's grace (#887) | close stdin, then SIGINT | `interrupt` request, then close at the idle boundary | same catch as `/cancel`: the interrupted turn's messages must be drained; needs a dev-bot run |

**Migrated to native:** several injected lines folded into one turn
([#1173](https://github.com/littlebearapps/untether/issues/1173) →
[#1252](https://github.com/littlebearapps/untether/issues/1252)) — each folded line is absorbed on its own per-line
`command_lifecycle` `started` / `completed` frame (CLI 2.1.327 capture, 2026-11-18); the FIFO inference is retired. A
CLI that folds without per-line frames would leave the line waiting until the 120 s
`claude.live_session.injected_turn_timeout` backstop, which is the drift signal.

**Trigger run budgets ([#1125](https://github.com/littlebearapps/untether/issues/1125), CLI 2.1.330, 2026-11-23,
built on probe 8):** a cron or webhook's `max_turns` / `max_budget_usd` are passed as the native `--max-turns=<n>` /
`--max-budget-usd=<x>` on that run's spawn only (after `extra_args`, so they win over an engine-wide copy). Both are
**partial** for a run: they count per query, so a live session's background wake turns each get a fresh allowance.
Untether fills only that gap: it adds up the run's `num_turns` and per-turn cost deltas and, after the turn that reaches
either limit, refuses further input and closes the session at idle (the #896 "Stop at limit" path, scope
`trigger_turns` / `trigger_budget`). `--max-turns` is hidden from `--help`; `_209_HIDDEN` in the drift test fails if
the parser drops it. There is no native wall-clock limit: `max_elapsed_s` is Untether's timer, and when it fires the
open turn is ended with the native `interrupt` request (`interrupt_pending_turn(any_turn=True)`, the #845 helper,
without its "approval pending" condition), then the usual `/cancel` teardown; an idle live session is closed with
reason `max_elapsed`. `/cancel` itself is unchanged. Not live-tested yet (TR-1125a–e).

**Custom because native fails a "works on Untether's surface" test:**

| Untether feature | Why native doesn't count |
|---|---|
| `/usage` and the opt-in `[footer] show_subscription_usage` line (OAuth usage endpoint + credentials file) | the on-demand `get_usage` control request is on the CLI's stdin (2.1.328) but experimental in the SDK; `rate_limit_event` fires on status change only. Existing exception to the "no undocumented endpoints" tier — don't extend it. The default near-limit warning on finals is native: built from the run's `rate_limit_event` snapshot, no token read ([#1150](https://github.com/littlebearapps/untether/issues/1150)) |
| Loop mode owning the schedule | `CronCreate` / `ScheduleWakeup` fire only while the process is alive and idle, with no catch-up |
| Not carrying out a cancelled prompt ([#1930](https://github.com/littlebearapps/untether/issues/1930), 2026-12-29, CLI 2.1.358) | `--resume-session-at=<assistant uuid>` with `--resume-drops-turn=<prompt uuid>` (both hidden from `--help`) does drop the last turn with stream-json input, and a plain resume afterwards stays clean. But it needs an answer to go back to: for the first prompt of a conversation, where it happens most, the CLI refuses (`Resume rejected by --resume-drops-turn`). It also can't take back work promised in a turn that was answered. The note is in the prompt, not in `--append-system-prompt`: that one would hold for the whole live process and break its prompt cache. Retire when a resume can drop a first turn and the CLI marks a stopped task's follow-up as cancelled |
| `/continue` resumes by id ([#1936](https://github.com/littlebearapps/untether/issues/1936), 2026-12-29, CLI 2.1.358) | `--continue` takes the transcript file written last, and the CLI writes to it as it exits: the session that closes last wins, not the one used last (2 processes, one folder: 1 of 1 with plain `claude`, 5 of 5 through Untether). No flag lists sessions, so Untether reads the `timestamp` of the last message in the folder's transcripts and passes the native `--resume=<id>`. Retire when `--continue` goes by the last message |
| Outbox file delivery | `SendUserFile` needs a Remote Control client or cloud session |
| Keeping the answer written before a Stop hook continued the turn ([#1375](https://github.com/littlebearapps/untether/issues/1375), closes [#1364](https://github.com/littlebearapps/untether/issues/1364); 2026-11-22, CLI 2.1.330) | No native field or marker: `result` is the final assistant message only, the stream has no "Stop hook continued" event (`terminal_reason` has `stop_hook_prevented` / `hook_stopped` only; the marker lives in the transcript file), a Stop hook's `systemMessage` never reaches the model, and the only switches (disable all hooks, `--safe-mode`, `--setting-sources`) are all-or-nothing. Custom: the runner snapshots the last main-thread text at the turn's first Stop `hook_started` (none when a main-thread `tool_use` came after it), and when main-thread text follows, the result shows the snapshot, a blank line, then `result` (skipped when `result` already contains it). Follow-up paragraphs whose every line is already in the answer are dropped ([#1393](https://github.com/littlebearapps/untether/issues/1393)), and a follow-up that restates the whole answer in other words (at least 65 % of the longer text's words shared, in any order) is shown alone instead ([#1446](https://github.com/littlebearapps/untether/issues/1446); the log's `restated=True`). The hook's output is never decoded (#812). Needs `--include-hook-events`; without it nothing changes. Logs `claude.stop_hook.answer_kept`. Retire when anthropics/claude-code#103777 gives `result` (or the stream) the pre-hook answer. |
| Holding a live session open while a session-owned Codex plugin job runs ([#1186](https://github.com/littlebearapps/untether/issues/1186), 2026-11-18, CLI 2.1.325, `codex@openai-codex` 1.0.6) | The plugin's `SessionEnd` hook kills the session's `queued`/`running` `--background` jobs on every process exit and ignores `SessionEnd.reason`; no flag or env lets a host say "the session continues" (`disableAllHooks` drops every hook, `--bare` drops OAuth). **Exception to native-first (D12, Nathan 2026-11-18):** `utils/codex_plugin_jobs.py` reads the plugin's private job state read-only (`~/.claude/plugins/data/codex-openai-codex/state/*/state.json`; the plugin's world-writable `$TMPDIR/codex-companion` fallback, used only outside Claude Code, is never read) — never writes or deletes it, and skips a symlinked root, a symlinked / non-regular / foreign-owned / over-1 MiB `state.json` (opened `O_NOFOLLOW | O_NONBLOCK`); missing or unreadable files mean no hold (today's behaviour). The idle close (`idle_no_tasks`) is deferred while a job for this session is queued/running with a live pid, re-checked each idle grace and still bounded by `live_session_max_s`; logs `claude.live_session.hold reason=codex_plugin_job jobs=<n>`. Other closes (cap, `/cancel`, `/new`, changed settings, restart) still stop the job, and the closing notice names it (#1186 step 3); the plugin's `SessionEnd` deletes the job record, so `/codex:result` can't fetch a stopped job. Remove when openai/codex-plugin-cc#822 ships. Not covered ([#1253](https://github.com/littlebearapps/untether/issues/1253), option A, 2026-11-18): the plugin runs one broker per git toplevel and any session's `SessionEnd` shuts it down, so another session (Untether or terminal) ending in the same repo stops this session's job; no hold for that (upstream openai/codex-plugin-cc#671, PR #623). Workaround in the FAQ: one git repo per project, `codex exec` for long jobs. |

**Second `initialize` as a pending-requests probe ([#837](https://github.com/littlebearapps/untether/issues/837), zero-token probe 2026-11-22, CLI 2.1.330).** Two `initialize` requests on one stream-json process with no user message: both answer `success` with `pending_permission_requests: []` (a sibling of `response`), `response.session_state: "idle"`; the second emits no `system/init`, re-runs no SessionStart hook and resets no state. Its only extra frame is a `system/background_tasks_changed` snapshot (the CLI's current list, which Untether already reconciles idempotently). One tiny haiku run (≈$0.005) with a `Write` approval pending: the second `initialize` returned `session_state: "requires_action"` and the request (`{type, request_id, request:{subtype:"can_use_tool", tool_name:"Write",…}}`); permission mode unchanged; the request was still answered normally afterwards. No harmful side effect, so `[watchdog] control_request_cli_probe` (default off) uses it detect-only: when `control_request.unanswerable` flags a request, one probe (`ut_pending_probe_<sid>_<n>`, ≤ 1 per session per 30 min, 5 s timeout) decides `control_request.cli_pending_check pending=true|false|unknown`, and the WARN adds `cli_not_pending` when the CLI no longer lists it. Unknown when the field is missing, on timeout, for a synthetic `da:` button, or when the id was registered after the write, answered meanwhile or in flight. Nothing is pruned yet (needs fleet data). The reply line resets the runner watchdog's idle clock once per probe.

**No native equivalent:** the live-session lifetime cap (`live_session_max_s`; CLI 2.1.296 has no session-lifetime or idle-exit flag in `--help` — only closing stdin ends a stream-json session; re-checked 2026-10-11 for #887), stall and liveness watchdogs, diff previews, Pause & Outline, approval reminders, daily
budget, empty-resume quarantine and auto-continue (upstream-bug workarounds), wake-ack consolidation, the notice when a
loop ends at a `[loop]` cap ([#1004](https://github.com/littlebearapps/untether/issues/1004): the iteration and duration
caps are Untether's own, and in a Loop-on chat the CLI holds no job to expire. Its own 7-day expiry is silent on the
stream anyway — CLI 2.1.296 writes a debug line and the `tengu_scheduled_task_expired` telemetry event, no
stream-json event or hook; nothing in `--help`; re-checked 2026-10-12 against the binary and the scheduled-tasks docs).

### Probe 8: print-only flags on the control-channel spawn ([#1124](https://github.com/littlebearapps/untether/issues/1124))

Run 2026-11-19 on CLI **2.1.328**, subscription login, `haiku`, spawned the way Untether's control channel spawns
(no `-p`, stream-json both ways, PIPE stdin, `initialize` + user message on stdin). Eight tiny runs.

- The control-channel spawn **is print mode** to the CLI: with no stdin input it fails with "Input must be provided …
  when using --print". So the flags `--help` marks "(only works with --print)" apply.
- `--max-turns` is **hidden from `--help` (by 2.1.325) but still parsed and honoured**: `--max-turns 1` on a
  two-call prompt → result `error_max_turns`, `terminal_reason: "max_turns"`. It counts per query: with
  `--max-turns 2`, a follow-up user message in the same live process ran its own two calls. A run-wide cap needs
  Untether's own guard on top (#1125). `tests/test_claude_cli_schema_drift.py` pins it in `_209_HIDDEN`.
- `--max-budget-usd` is honoured: `0.0001` → `error_max_budget_usd`, `terminal_reason: "budget_exhausted"`, after the
  first call (overshoots, as documented). Whether it caps per query or per live process was not checked.
- `--permission-prompts none` works without `-p`: a prompting tool is denied with no `can_use_tool` request
  (candidate for native unattended denial, #1121). `--permission-prompts host` **alone** does not route
  `can_use_tool` to stdin (the tool was refused with the CLI's default text), so it is **not** a replacement for
  `--permission-prompt-tool stdio` (#750); keep the hidden flag.
- `--fallback-model=sonnet,opus` is accepted on the control-channel spawn; a fallback equal to `--model` is not
  rejected at parse time.

Adopting the `claude-agent-sdk` Python package in place of the hand-written control channel is deferred (Nathan,
2026-10-11).

## See also

- [Error Reference](../../errors.md) — actionable hints for common engine errors
