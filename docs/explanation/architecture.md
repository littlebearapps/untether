# Untether Architecture & Lifecycle

## Layer Diagram

```mermaid
flowchart TB
    subgraph CLI["CLI Layer"]
        cli[cli/]
        cli_desc["Entry point, config loading, lock file"]
    end

    subgraph Plugins["Plugin Layer"]
        entrypoints[plugins.py<br/>entrypoint discovery]
        engines[engines.py]
        transports[transports.py]
        commands[commands.py]
        api[api.py<br/>public plugin API]
    end

    subgraph Orchestration["Orchestration Layer"]
        router[AutoRouter<br/>router.py]
        scheduler[ThreadScheduler<br/>scheduler.py]
        projects[ProjectsConfig<br/>config.py]
        runtime[TransportRuntime<br/>transport_runtime.py]
    end

    subgraph Bridge["Bridge Layer"]
        tg_bridge[telegram/loop.py<br/>run_main_loop]
        runner_bridge[runner_bridge.py<br/>handle_message]
    end

    subgraph Runner["Runner Layer"]
        runner_proto[Runner Protocol<br/>runner.py]
        runners[runners/<br/>claude, codex, opencode, pi, antigravity,<br/>gemini + amp (deprecated)]
        schemas[schemas/<br/>JSONL decoders]
    end

    subgraph Transport["Transport Layer"]
        transport[Transport Protocol]
        presenter[Presenter Protocol]
        tg_client[telegram/client.py]
        tg_render[telegram/render.py]
        markdown[markdown.py]
    end

    subgraph Triggers["Triggers Layer"]
        trigger_server[triggers/server.py<br/>webhook HTTP server<br/>multipart, rate limit]
        trigger_cron[triggers/cron.py<br/>cron scheduler<br/>timezone, run_once]
        trigger_manager[triggers/manager.py<br/>TriggerManager<br/>hot-reload + pause/resume]
        trigger_dispatch[triggers/dispatcher.py<br/>dispatch to run_job]
        trigger_actions[triggers/actions.py<br/>file_write, http_forward, notify_only]
        trigger_fetch[triggers/fetch.py<br/>cron data-fetch]
        trigger_ssrf[triggers/ssrf.py<br/>SSRF protection]
    end

    subgraph External["External"]
        agent_clis[Agent CLIs<br/>claude, codex, opencode, pi, agy, gemini, amp]
        telegram_api[Telegram Bot API]
        webhook_sources[Webhook Sources<br/>GitHub, CI, etc.]
    end

    cli --> router
    cli --> scheduler
    cli --> projects
    cli --> engines
    cli --> transports
    cli --> commands
    engines --> entrypoints
    transports --> entrypoints
    commands --> entrypoints
    router --> runtime
    projects --> runtime
    router --> tg_bridge
    scheduler --> tg_bridge
    runtime --> tg_bridge
    tg_bridge --> commands
    tg_bridge --> runner_bridge
    runner_bridge --> runner_proto
    runner_proto --> runners
    runners --> schemas
    runners --> agent_clis
    runner_bridge --> transport
    runner_bridge --> presenter
    transport --> tg_client
    presenter --> tg_render
    presenter --> markdown
    tg_client --> telegram_api
    webhook_sources --> trigger_server
    trigger_server --> trigger_manager
    trigger_cron --> trigger_manager
    trigger_server --> trigger_dispatch
    trigger_server --> trigger_actions
    trigger_cron --> trigger_dispatch
    trigger_cron --> trigger_fetch
    trigger_dispatch --> runner_bridge
    trigger_actions --> trigger_ssrf
```

---

## Plugin Architecture

Untether discovers plugins via Python entrypoints and keeps loading lazy:

- **Engine backends** (`untether.engine_backends`)
- **Transport backends** (`untether.transport_backends`)
- **Command backends** (`untether.command_backends`)

Entrypoint names become plugin IDs, are validated up front (reserved names, regex),
and are only loaded when needed. The public surface for plugin authors lives in
`untether.api`, while transports and commands interact with core routing via
`TransportRuntime`.

---

## Domain Model

```mermaid
classDiagram
    class ResumeToken {
        +engine: EngineId
        +value: str
    }

    class Action {
        +id: str
        +kind: ActionKind
        +title: str
        +detail: dict
    }

    class StartedEvent {
        +type: "started"
        +engine: EngineId
        +resume: ResumeToken
        +title: str?
    }

    class ActionEvent {
        +type: "action"
        +engine: EngineId
        +action: Action
        +phase: started|updated|completed
        +ok: bool?
        +message: str?
    }

    class CompletedEvent {
        +type: "completed"
        +engine: EngineId
        +ok: bool
        +answer: str
        +resume: ResumeToken?
        +usage: dict?
    }

    StartedEvent --> ResumeToken
    ActionEvent --> Action
    CompletedEvent --> ResumeToken

    note for Action "ActionKind: command | tool | file_change |\nweb_search | subagent | note | turn | warning | telemetry"
```

---

## Message Lifecycle

```mermaid
sequenceDiagram
    participant User
    participant Telegram
    participant Bridge as telegram/loop.py
    participant Scheduler as ThreadScheduler
    participant RunnerBridge as runner_bridge.py
    participant Runner
    participant AgentCLI as Agent CLI
    participant Command as Command Plugin

    User->>Telegram: Send message
    Telegram->>Bridge: poll_incoming()

    Bridge->>Bridge: Parse slash command
    alt Command plugin
        Bridge->>Command: handle(ctx)
        Command->>RunnerBridge: run_one/run_many (optional)
        RunnerBridge->>Telegram: Send progress/final
    else Default routing
        Bridge->>Bridge: Parse directives<br/>(/&lt;engine-id&gt;, /&lt;project-alias&gt;, @branch)
        Bridge->>Bridge: Extract resume token<br/>from reply
        Bridge->>Bridge: Resolve worktree<br/>(if @branch)

        Bridge->>Scheduler: enqueue(ThreadJob)
        Scheduler->>RunnerBridge: handle_message()

        RunnerBridge->>Telegram: Send progress message
        RunnerBridge->>Runner: run(prompt, resume)
    end

    Runner->>AgentCLI: Spawn subprocess

    loop JSONL Stream
        AgentCLI-->>Runner: JSONL event
        Runner-->>RunnerBridge: UntetherEvent
        RunnerBridge->>Telegram: Edit progress message
    end

    AgentCLI-->>Runner: Completed
    Runner-->>RunnerBridge: CompletedEvent
    RunnerBridge->>Telegram: Send final answer
    RunnerBridge->>Telegram: Delete progress message
```

---

## Runner Execution Flow

```mermaid
flowchart TD
    A[runner.run\nprompt, resume_token] --> B[Acquire Session Lock<br/>SessionLockMixin]

    B --> C[Build Command]

    C --> D{Engine?}
    D -->|Claude| D1["claude --output-format stream-json<br/>--input-format stream-json --verbose<br/>[--resume id] --permission-mode …<br/>(prompt as JSON on stdin;<br/>-p when no permission mode is set)"]
    D -->|Codex| D2["codex exec --json<br/>[resume &lt;token&gt;] -<br/>(or, with transport = app-server:<br/>codex app-server --listen stdio://,<br/>JSON-RPC on stdin/stdout)"]
    D -->|Pi| D3["pi --print --mode json<br/>--session &lt;id&gt; &lt;prompt&gt;"]
    D -->|OpenCode 1.x| D4["opencode run --format json<br/>[--session id] -- &lt;prompt&gt;<br/>(2.x refused before spawn)"]
    D -->|Antigravity| D7["agy --input-format stream-json<br/>--output-format stream-json<br/>[--conversation=id] --mode=… or<br/>--dangerously-skip-permissions<br/>(prompt on stdin)"]
    D -->|Gemini, deprecated| D5["gemini --output-format stream-json<br/>[--resume id] --prompt=&lt;prompt&gt;"]
    D -->|Amp, deprecated| D6["amp --stream-json<br/>-x &lt;prompt&gt;"]

    D1 --> E[Spawn Subprocess<br/>anyio.open_process]
    D2 --> E
    D3 --> E
    D4 --> E
    D7 --> E
    D5 --> E
    D6 --> E

    E --> F[Stream JSONL from stdout]

    F --> G[Decode with msgspec]
    G --> H[Translate to UntetherEvent]
    H --> I[yield event]
    I --> F

    F -->|EOF| J[Return]
```

## Live sessions (Claude Code)

The flow above ends at the first `result`. Since v0.36.0 a Claude Code run in a permission mode (the control-channel mode, without `-p`) is a **live session**: Untether keeps reading after the answer, so the process stays open while Claude Code has background work in flight ([#776](https://github.com/littlebearapps/untether/issues/776)).

```mermaid
sequenceDiagram
    participant User
    participant Bridge as runner_bridge.py
    participant Runner as ClaudeRunner
    participant CLI as claude (live)

    User->>Bridge: prompt
    Bridge->>Runner: run(prompt)
    Runner->>CLI: spawn + prompt on stdin
    CLI-->>Runner: result (turn 1)
    Runner-->>Bridge: final answer
    Note over CLI: background task, Monitor or<br/>ScheduleWakeup still running
    CLI-->>Runner: task_notification → new turn
    Runner-->>Bridge: TurnEvent (🔔 / 📡 / ⏰)
    Bridge->>User: wake-turn message
    User->>Bridge: follow-up
    Bridge->>Runner: live_followup writes to stdin<br/>(after the current turn ends)
    CLI-->>Runner: result (follow-up turn)
    Note over Runner,CLI: idle ~60 s with no background work,<br/>or background hold / 4 h cap reached
    Runner->>CLI: close stdin (graceful exit)
```

- **Turns.** Each later turn arrives as a `TurnEvent` segment and is delivered as its own Telegram message. Background work is tracked from Claude Code's own `system/task_*` events; the background status message ([`background_status.py`](module-map.md#rendering-and-progress)) is built from the same task map.
- **Follow-ups.** `ThreadScheduler` still serialises jobs per thread, but a queued follow-up for a live session is written into the running process (`live_followup.py`) instead of waiting for it to exit and `--resume`-ing. A [steered](../how-to/steer-follow-ups.md) message is written straight away and read at the next tool boundary.
- **Closing.** The session closes by closing stdin: about a minute after the last turn when nothing is running, after `[watchdog] post_result_bg_max_hold` (30 min) with no background activity, or at `live_session_max_s` (4 h). `/cancel`, `/new`, settings changes (including a `/ctx` change, so the next message resumes in the new directory, [#996](https://github.com/littlebearapps/untether/issues/996)) and restarts close it too, with a notice. A clean close is not quarantined, so the next message resumes the same session. A process killed from outside Untether while idle gets its own `⚠️ … ended unexpectedly` notice ([#1001](https://github.com/littlebearapps/untether/issues/1001)).
- **Per-run state.** Runner instances are shared across chats, so each run publishes its own stream and PID through a per-run handle rather than shared runner attributes ([#510](https://github.com/littlebearapps/untether/issues/510)).

`[watchdog] live_sessions = false` restores the stop-at-first-answer behaviour. See the [Claude runner reference](../reference/runners/claude/runner.md#live-sessions-776) for the protocol details.

Since v0.36.2 two more engines keep a process open between turns, through the same engine-neutral seam (`live_sessions.py`):

- **Codex on the app-server transport** keeps its `codex app-server` process after an answer; a follow-up starts a new turn in it, and `/steer` uses Codex's own `turn/steer`. It closes after `post_result_limbo_grace` idle, at `live_session_max_s` (at the next turn boundary), or on `/cancel`, `/new`, a restart or a change of model, mode, project or trust. `[watchdog] live_sessions = false` turns it off too. Cron and webhook runs never stay live. See the [Codex runner reference](../reference/runners/codex/runner.md#transports).
- **Antigravity CLI**, opt-in with `[antigravity] live_sessions = true`, keeps a warm `agy` process for Workspace and Full access chat runs (`antigravity/live.py`) and writes a follow-up into it between turns. Ask me, Plan first, cron and webhook runs still start one `agy` per run.

---

## Resume Token Flow

```mermaid
sequenceDiagram
    participant User
    participant Bridge
    participant Runner
    participant CLI as Agent CLI

    Note over User,CLI: New Conversation
    User->>Bridge: "fix the bug"
    Bridge->>Runner: run(prompt, None)
    Runner->>CLI: claude "fix the bug"
    CLI-->>Runner: StartedEvent(resume=abc123)
    Runner-->>Bridge: Stream events
    Bridge->>User: Final message with:<br/>claude --resume abc123<br/>dir: project @branch

    Note over User,CLI: Resume Conversation
    User->>Bridge: Reply: "now add tests"
    Bridge->>Bridge: extract_resume(reply_text)<br/>→ ResumeToken(claude, abc123)
    Bridge->>Bridge: parse_context_line()<br/>→ project, branch
    Bridge->>Runner: run("now add tests", token)
    Runner->>CLI: claude --resume abc123 "now add tests"
    CLI-->>Runner: Continues session
    Runner-->>Bridge: Stream events
    Bridge->>User: Final message
```

---

## Component Dependencies

```mermaid
flowchart TD
    cli[cli/] --> config[config.py]
    cli --> engines[engines.py]
    cli --> transports[transports.py]
    cli --> commands[commands.py]
    cli --> lockfile[lockfile.py]

    engines --> plugins[plugins.py]
    transports --> plugins
    commands --> plugins

    engines --> backends[backends.py]

    backends --> runners[runners/]
    backends --> runner[runner.py]

    subgraph runners[runners/]
        claude[claude.py]
        codex[codex.py]
        opencode[opencode.py]
        pi[pi.py]
        antigravity[antigravity.py]
        gemini[gemini.py]
        amp[amp.py]
    end

    subgraph schemas[schemas/]
        claude_s[claude.py]
        codex_s[codex.py]
        opencode_s[opencode.py]
        pi_s[pi.py]
        antigravity_s[antigravity.py]
        gemini_s[gemini.py]
        amp_s[amp.py]
    end

    claude --> claude_s
    codex --> codex_s
    opencode --> opencode_s
    pi --> pi_s
    antigravity --> antigravity_s
    gemini --> gemini_s
    amp --> amp_s

    cli --> router[router.py]
    tg_bridge --> runtime[transport_runtime.py]
    runtime --> router
    runtime --> config
    tg_bridge --> commands

    runner --> runner_bridge[runner_bridge.py]
    runner_bridge --> tg_bridge

    tg_bridge --> client[telegram/client.py]
    tg_bridge --> render[telegram/render.py]

    client --> transport[transport.py]

    runner_bridge --> progress[progress.py]
    runner_bridge --> events[events.py]

    render --> presenter[presenter.py]
    presenter --> markdown[markdown.py]
```

---

## Configuration Structure

```mermaid
flowchart LR
    subgraph Config["~/.untether/"]
        toml[untether.toml]
        lock[untether.lock]
        state["state files (JSON)<br/>chat prefs, sessions, topics,<br/>active_progress, last_update_id,<br/>active_loops, daily_cost, stats,<br/>session_costs, session_quarantine,<br/>run_once_fired / run_once_pending,<br/>triggers_history,<br/>antigravity_seen_config / antigravity_notices"]
    end

    subgraph toml_contents["untether.toml"]
        direction TB
        global["transport<br/>default_engine<br/>default_project<br/>watch_config"]
        telegram_cfg["[transports.telegram]<br/>bot_token = ...<br/>chat_id = ...<br/>allowed_user_ids = [...]"]
        plugins_cfg["[plugins]<br/>enabled = [...]"]
        plugins_extra["[plugins.mycommand]<br/>setting = ..."]
        claude_cfg["[engines.claude]<br/>model = ...<br/>permission_mode = ..."]
        codex_cfg["[engines.codex]<br/>model = ..."]
        agy_cfg["[engines.antigravity]<br/>model = ...<br/>permission_mode = workspace / ask / plan / full"]
        runtime_cfg["[progress] [watchdog] [footer]<br/>[cost_budget] [loop] [security]"]
        triggers_cfg["[triggers]<br/>[[triggers.crons]]<br/>[[triggers.webhooks]]"]
        projects_cfg["[projects.alias]<br/>path = ...<br/>worktrees_dir = ...<br/>default_engine = ..."]
    end

    toml --> toml_contents
```

---

## Thread Scheduling

```mermaid
flowchart TD
    subgraph Incoming[Incoming Messages]
        m1[Message 1<br/>new thread]
        m2[Message 2<br/>reply to thread A]
        m3[Message 3<br/>reply to thread A]
        m4[Message 4<br/>new thread]
    end

    subgraph Scheduler[ThreadScheduler]
        direction TB
        q1[Thread A Queue]
        q2[Thread B Queue]
        q3[Thread C Queue]
    end

    subgraph Workers[Worker Tasks]
        w1[Worker A]
        w2[Worker B]
        w3[Worker C]
    end

    m1 --> q2
    m2 --> q1
    m3 --> q1
    m4 --> q3

    q1 --> w1
    q2 --> w2
    q3 --> w3

    w1 --> runner1[Runner.run]
    w2 --> runner2[Runner.run]
    w3 --> runner3[Runner.run]

    note1[Jobs in same thread<br/>execute sequentially]
    note2[Different threads<br/>execute in parallel]
```

---

## Summary

| Layer | Components | Responsibility |
|-------|------------|----------------|
| **CLI** | `cli/` | Entry point, config, lock |
| **Plugins** | `plugins.py`, `engines.py`, `transports.py`, `commands.py`, `api.py` | Entrypoint discovery, plugin loading, public API boundary |
| **Orchestration** | `router.py`, `scheduler.py`, `config.py` | Engine selection, job queuing, project config |
| **Bridge** | `telegram/loop.py`, `telegram/bridge.py`, `runner_bridge.py` | Message handling, execution coordination |
| **Runner** | `runner.py`, `runners/*.py`, `schemas/*.py` | Agent CLI subprocess, JSONL parsing, event translation |
| **Transport** | `transport.py`, `presenter.py`, `telegram/client.py` | Telegram API, message rendering |
| **Triggers** | `triggers/server.py`, `triggers/cron.py`, `triggers/manager.py`, `triggers/dispatcher.py`, `triggers/actions.py`, `triggers/fetch.py`, `triggers/ssrf.py`, `triggers/auth.py`, `triggers/rate_limit.py`, `triggers/describe.py`, `triggers/history.py`, `triggers/templating.py` | Webhook server (multipart, rate limit, `503 triggers paused`), cron scheduler (timezone, data-fetch, `run_once`), `TriggerManager` for hot-reload + master pause/resume toggle, fire-history persistence for `/stats` triggered/manual breakdown, non-agent actions (`file_write`/`http_forward`/`notify_only`), SSRF protection, HMAC/bearer auth, human-friendly cron description |
| **Domain** | `model.py`, `progress.py`, `events.py` | Event types, action tracking |
| **Utils** | `worktrees.py`, `utils/*.py`, `markdown.py` | Git worktrees, formatting, paths |
