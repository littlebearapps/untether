# Module map

This page is a high-level map of Untether’s internal modules: what they do and how they fit together.

## Entry points

| Module | Responsibility |
|--------|----------------|
| `cli/` | Typer CLI package (`run.py`, `doctor.py`, `config.py`, `init.py`, `onboarding_cmd.py`, `plugins.py`, `agy_gate.py` for `untether agy-gate install` / `uninstall` / `status`); loads settings, selects engine/transport, runs the transport backend. |
| `telegram/backend.py` | Telegram transport backend: validates config, runs onboarding, builds and runs the Telegram bridge. |

## Orchestration and routing

| Module | Responsibility |
|--------|----------------|
| `runner_bridge.py` | Transport-agnostic orchestration: per-message handler, progress updates, final render, cancellation, resume coordination. |
| `router.py` | Auto-router: resolves resume tokens by polling runners; selects a runner for a message. |
| `scheduler.py` | Per-thread FIFO job queueing with serialisation. |
| `directives.py`, `context.py`, `worktrees.py` | Directive parsing (`/<engine>`, `/<project>`, `@branch`, `dir:` lines), run context types, and branch worktree creation. |
| `transport_runtime.py` | Facade used by transports and commands to resolve messages and runners without importing internal router/project types. |
| `cost_tracker.py` | Per-run and daily cost tracking with budget alerts (checked when a result arrives; the daily gate before a run lives in `budget_gate.py`). |
| `budget_gate.py` | `[cost_budget] auto_cancel` ("Stop at limit"): refuses new runs once today's total reaches `max_cost_per_day`, until local midnight ([#896](https://github.com/littlebearapps/untether/issues/896)). |
| `session_stats.py` | Per-engine run counts, actions and durations behind `/stats`. |
| `error_hints.py` | Maps engine error text to the actionable hints shown in Telegram. |
| `shutdown.py` | Graceful shutdown state and drain logic. |
| `live_followup.py` | Writes a queued follow-up into a still-running Claude session (live sessions) instead of resuming a new process. |
| `live_sessions.py` | Engine-neutral seam for live sessions: the bridge, scheduler and steer code ask it for an engine's backend instead of importing the Claude runner. The backends are Claude, Codex on the app-server transport ([#964](https://github.com/littlebearapps/untether/issues/964)) and Antigravity's warm `agy` process ([#977](https://github.com/littlebearapps/untether/issues/977)); `steer_backend` picks the steer target. |
| `session_costs.py` | Per-session cost and token ledger, so a resumed session's running totals are recorded per run. |
| `session_quarantine.py` | Persisted markers for sessions that must not be resumed (empty-resume recovery). |
| `permission_audit.py` | Startup / reload audit of Claude permission modes and crons that would wait for an approval tap. |
| `telegram/at_scheduler.py` | One-shot delayed runs from `/at <duration>`; in-memory state, drained on shutdown. |
| `loop_scheduler.py` | Loop mode: runs Claude's `/loop` schedules (declined `CronCreate` calls) and long `ScheduleWakeup`s with the `[loop]` caps, plus the cancel and cron-suppression records; persists `active_loops.json` so loops survive restart. Mirrors `at_scheduler` API. |
| `orphan_approvals.py` | Pushed standalone Approve / Deny message for a background agent's approval request that arrives while a Claude session is idle; re-sent after 10 min, then every 30 min, and removed once answered. |

## Domain model and events

| Module | Responsibility |
|--------|----------------|
| `model.py` | Domain types: resume tokens, events, actions, run results. |
| `runner.py` | Runner protocol and event queue utilities. |
| `events.py` | Event factory helpers for building Untether events consistently. |

## Rendering and progress

| Module | Responsibility |
|--------|----------------|
| `progress.py` | Progress tracking: reduces untether events into progress snapshots. |
| `markdown.py` | Markdown formatting for progress/final messages; includes helpers like elapsed formatting. |
| `background_status.py` | Live background-task block and status message for Claude live sessions; the block also renders Antigravity's background rows. |
| `background_tasks.py` | The shape a background task must have for that block (`BackgroundTaskView`), and a plain implementation for engines without Claude's native task events ([#978](https://github.com/littlebearapps/untether/issues/978)). |
| `presenter.py` | Presenter protocol: converts `ProgressState` into transport-specific messages. |
| `transport.py` | Transport protocol: send/edit/delete abstractions and message reference types. |

## Telegram implementation

| Module | Responsibility |
|--------|----------------|
| `telegram/loop.py` | Main update loop: polls updates, filters and classifies messages, dispatches built-in commands and runs, applies config hot-reload. |
| `telegram/bridge.py` | `TelegramPresenter`, `TelegramBridgeConfig` and `TelegramTransport`, plus the cancel/send helpers (`run_main_loop` here delegates to `loop.py`). |
| `telegram/parsing.py` | Parses Bot API updates into incoming messages and callbacks. |
| `telegram/client.py`, `telegram/client_api.py`, `telegram/outbox.py` | Telegram API wrapper, the pooled `httpx` Bot API client, and the paced outbox with retry semantics. |
| `telegram/chat_sessions.py`, `telegram/topic_state.py`, `telegram/chat_prefs.py` | Persisted chat sessions, forum-topic bindings and sessions, and per-chat preferences. |
| `telegram/render.py` | Telegram markdown rendering and trimming. |
| `telegram/onboarding.py` | Interactive setup and setup validation UX. |
| `telegram/commands/*` | In-chat command handlers (`/agent`, `/file`, `/topic`, `/ctx`, `/new`, …). |
| `telegram/outbox_delivery.py` | Agent-initiated file delivery: scan outbox, send files as Telegram documents, cleanup. |
| `telegram/progress_persistence.py` | Active progress message persistence for orphan cleanup on restart. |
| `telegram/first_start.py` | Holds a message sent while a chat's first run hasn't reported its session yet, so it resumes that conversation instead of starting a second; `/cancel` and `/new` drop it ([#1157](https://github.com/littlebearapps/untether/issues/1157)). |
| `telegram/steer.py`, `telegram/followup_mode.py` | `/steer` / `/queue` and the per-chat follow-up mode (Claude live sessions, Codex app-server `turn/steer`; Antigravity runs through the agy gate). |
| `telegram/settings_barrier.py` | Makes a prompt (or a settings readout) wait for the settings commands sent before it in the same chat, so it runs with the new setting ([#1265](https://github.com/littlebearapps/untether/issues/1265), [#1539](https://github.com/littlebearapps/untether/issues/1539)). |
| `telegram/pending_finals.py` | Keeps a final answer whose send certainly failed (`pending_finals.json`) and sends it again once Telegram answers or after a restart ([#1207](https://github.com/littlebearapps/untether/issues/1207)). |
| `telegram/arrival_order.py` | Keeps a session scope's follow-ups in the order they arrived ([#1164](https://github.com/littlebearapps/untether/issues/1164)). |
| `telegram/files.py` | File-transfer path rules, including deny-glob matching shared by `/file`, outbox and `/browse`. |
| `telegram/voice.py` | Voice-note transcription, including the default vocabulary hint. |
| `telegram/reply_context.py` | Appends the replied-to message and any selected quote to the prompt as bounded, clearly marked context ([#736](https://github.com/littlebearapps/untether/issues/736)). |
| `telegram/budget_notice.py` | Telegram side of the daily budget gate: the "Daily budget reached" notice and its one-shot **Run anyway** button ([#896](https://github.com/littlebearapps/untether/issues/896)). |
| `telegram/approval_originator.py` | Opt-in `approval_originator_only`: only the person who started a run can answer its approval buttons and questions ([#388](https://github.com/littlebearapps/untether/issues/388)). |
| `telegram/engine_defaults.py`, `telegram/engine_overrides.py` | Per-message engine resolution (topic → chat → project → global defaults) and the per-chat engine overrides (`/model`, `/reasoning`, `/planmode`, Loop mode), incl. the one-shot `auto` → `plan-auto` migration. |
| `telegram/topics.py`, `telegram/listen_mode.py` | Forum-topic scope helpers (which topic `/new` and `/cancel` act on) and the per-chat listen mode (`all` / `mentions`). |
| `telegram/offset_persistence.py`, `telegram/state_store.py` | Persisted Telegram `update_id` offset (`last_update_id.json`) and the versioned JSON state store behind the chat/topic state files. |

## Plugins

| Module | Responsibility |
|--------|----------------|
| `plugins.py` | Entrypoint discovery and lazy loading (capture load errors, filter by enabled list). |
| `engines.py` | Engine backend discovery and loading via entrypoints. |
| `transports.py` | Transport backend discovery and loading via entrypoints. |
| `commands.py` | Command backend discovery and loading via entrypoints; command execution helpers. |
| `ids.py` | Shared ID regex and collision checks for plugin ids and Telegram command names. |
| `api.py` | Public plugin API boundary (`untether.api` re-exports). |

## Runners and schemas

| Module | Responsibility |
|--------|----------------|
| `runners/*` | Engine runner implementations (Claude Code, Codex, OpenCode, Pi, Antigravity CLI, and the deprecated Gemini CLI and Amp). |
| `runners/run_options.py` | Per-run options (model, reasoning, permission mode) and the Claude permission-mode tables. |
| `runners/extra_args_guard.py` | Rejects approval- and sandbox-bypass flags in `extra_args`. |
| `runners/tool_actions.py` | Shared tool-call → action kind and title mapping used by the runners' event translation. |
| `runners/codex_app_server.py`, `runners/codex_rpc.py` | Codex's opt-in app-server transport (`transport = "app-server"`): the JSON-RPC peer for `codex app-server --listen stdio://` and the runner that maps its notifications to Untether events, plus approval tiers, plan mode and live sessions ([#962](https://github.com/littlebearapps/untether/issues/962)). |
| `runners/codex_approvals.py` | Codex app-server approval cards: maps each button to Codex's own decision ([#963](https://github.com/littlebearapps/untether/issues/963)). |
| `runners/codex_reads.py` | Zero-token reads from a short-lived `codex app-server`: plan quota for `/usage`, the model catalogue for the Reasoning page, config and web-search support ([#966](https://github.com/littlebearapps/untether/issues/966), [#846](https://github.com/littlebearapps/untether/issues/846)). |
| `schemas/*` | msgspec schemas / decoders for engine JSONL streams. |
| `interactive/*` | Engine-neutral registry of approval and question cards awaiting an answer, their button callback data, diff / command previews, and the unattended-run reply ([#960](https://github.com/littlebearapps/untether/issues/960)). |

## Antigravity CLI

| Module | Responsibility |
|--------|----------------|
| `runners/antigravity.py` | The `agy` runner: argv, permission-mode decision (`decide_antigravity_mode`, the only source of the bypass flag), stream translation and background task map ([#558](https://github.com/littlebearapps/untether/issues/558)). |
| `utils/antigravity_argv.py` | The one place a user-influenced value becomes part of agy's argv (allow-listed, joined `--flag=value`). |
| `utils/antigravity_redact.py` | One redaction pass for every piece of agy text Untether surfaces. |
| `utils/antigravity_agent.py` | The no-shell `untether-workspace` agent file for Workspace and Plan first runs ([#1037](https://github.com/littlebearapps/untether/issues/1037)). |
| `utils/antigravity_plan.py`, `telegram/commands/antigravity_plan.py` | Plan first: finding the plan artifact, and the Approve Plan / Deny / Let's discuss card ([#981](https://github.com/littlebearapps/untether/issues/981)). |
| `utils/antigravity_scan.py`, `utils/antigravity_state.py` | Planted-config scan of agy hooks, plugins, agents and MCP servers, and the small persisted state behind it (seen config, notices). |
| `utils/antigravity_quota.py` | Zero-token `agy -p /<command>` probes (`/usage`, `/credits`, `/effort`, `/config`). |
| `utils/antigravity_continue.py` | Finds the Antigravity conversation `/continue` may resume: the one agy last ran from the exact project directory ([#1039](https://github.com/littlebearapps/untether/issues/1039)). |
| `utils/antigravity_context.py` | Published context windows per Antigravity model, used for the estimated `~N% ctx` in the header ([#979](https://github.com/littlebearapps/untether/issues/979)). |
| `telegram/commands/_antigravity_mode_text.py` | How the Antigravity permission modes read in Telegram (`/config`, `/planmode`). |
| `antigravity/gate_*.py` | Untether's agy gate plugin: files and install (`gate_plugin`), readiness precheck (`gate_precheck`), per-run socket (`gate_server`), hook command (`gate_hook`), Ask me safe list and approval card (`gate_policy`), hook canary (`gate_canary`) ([#980](https://github.com/littlebearapps/untether/issues/980)). |
| `antigravity/gate_trust.py` | "Trust current config" for Ask me: fingerprints the agy hooks, plugins, agents and MCP servers a chat admin agreed to trust ([#1032](https://github.com/littlebearapps/untether/issues/1032)). |
| `antigravity/live.py` | Registry of warm `agy` processes for opt-in live sessions (`[antigravity] live_sessions`) ([#977](https://github.com/littlebearapps/untether/issues/977)). |

## Triggers

| Module | Responsibility |
|--------|----------------|
| `triggers/manager.py` | Mutable holder for crons + webhooks; hot-reload on TOML change; master `pause()` / `resume()` / `is_paused` toggle. |
| `triggers/server.py` | Webhook HTTP server (aiohttp); returns `503 triggers paused` while master pause is active; `/health` reflects paused state. |
| `triggers/dispatcher.py` | Routes webhook/cron fires to `run_job()` or non-agent action handlers. |
| `triggers/cron.py` | Cron matcher, timezone-aware scheduler loop. |
| `triggers/cron_expr.py` | 5-field cron grammar shared by the matcher and config validation. |
| `triggers/history.py` | Persistent JSON history of cron/webhook fire times for `/stats` triggered/manual breakdown. |
| `triggers/describe.py` | Human-friendly cron rendering for `/ping`, `/config → ⏰ Triggers`. |
| `triggers/actions.py`, `triggers/fetch.py` | Non-agent webhook actions (`file_write`, `http_forward`, `notify_only`) and cron `fetch` steps. |
| `triggers/auth.py`, `triggers/ssrf.py` | Webhook authentication and the SSRF guard for outbound trigger requests. |
| `triggers/rate_limit.py`, `triggers/templating.py` | Token-bucket rate limiting for webhooks and prompt templating from webhook payloads. |
| `triggers/caps.py` | The per-trigger daily run cap and quiet-hours check, with its counts in `triggers_caps.json` ([#1568](https://github.com/littlebearapps/untether/issues/1568)). |
| `triggers/journal.py` | The run journal: one JSON line per cron or webhook run in `triggers_runs.jsonl` (owner-only, never the prompt or answer) ([#1123](https://github.com/littlebearapps/untether/issues/1123)). |
| `triggers/run_once_state.py` | Persists fired and pending `run_once` crons (`run_once_fired.json`, `run_once_pending.json`) so one-shots never re-fire and a failed announce is retried. |

## Configuration and persistence

| Module | Responsibility |
|--------|----------------|
| `settings.py` | Loads `untether.toml` (TOML + env), validates with pydantic-settings. |
| `config.py` | Raw TOML read/write (merge/update without clobbering extra sections) and project config types. |
| `config_watch.py` | Watches `untether.toml` and triggers hot-reload (when `watch_config = true`). |
| `config_reload_notification.py` | Formats the Telegram notice after a reload ("No restart needed" / "Restart required"). |
| `service_manager.py`, `sdnotify.py` | Detects the systemd unit or launchd label running Untether so restart notices name the right service ([#927](https://github.com/littlebearapps/untether/issues/927)); systemd readiness / stopping notifications (`READY=1`, `STOPPING=1`). |
| `lockfile.py` | Single-instance lock (`untether.lock`) so two processes can't poll the same bot. |
| `runtime_loader.py` | Builds the runtime (engines, router, projects) from settings at startup and on reload. |
| `config_migrations.py` | One-time edits to on-disk config (e.g. legacy Telegram key migration). |

## Utilities

| Module | Responsibility |
|--------|----------------|
| `utils/env_policy.py` | Engine subprocess environment allowlist (`[security] env_extra_allow` / `env_extra_prefix_allow`). |
| `utils/env_audit.py` | Checks a running engine's real environment against that allowlist. |
| `utils/engine_argv.py` | Engine-neutral guard for user-influenced argv values ([#1034](https://github.com/littlebearapps/untether/issues/1034)). |
| `utils/usage_cache.py` | Short-lived cache for the Claude subscription-usage fetch behind `/usage` and the opt-in usage footer (the default near-limit warning reads the run's `rate_limit_event` instead, [#1150](https://github.com/littlebearapps/untether/issues/1150)). |
| `utils/error_display.py`, `utils/json_state.py` | User-facing error sanitisation, incl. `redact_url_secrets` for engine error cards ([#1151](https://github.com/littlebearapps/untether/issues/1151)); atomic JSON writes for state files. |
| `utils/paths.py` | Path/command relativisation helpers, and the per-run context variables (base directory, thread, sender, trigger source). |
| `utils/streams.py` | Async stream helpers: the line reader every engine uses (`LineReader`, `iter_bytes_lines`), which skips a line over 10 MB and carries on at the next (#907), and stderr draining. |
| `utils/subprocess.py` | Subprocess management helpers (terminate/kill best-effort). |
| `utils/proc_diag.py` | Process diagnostics for stall analysis (CPU, RSS, TCP, FDs, children). |

