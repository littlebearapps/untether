# Multi-engine workflows

This tutorial shows you how to use different engines for different tasks and set up defaults so you don't have to think about it. Swap between Claude Code, Codex, OpenCode, Pi and Antigravity CLI with a single prefix — from your phone, laptop, or any device with [Telegram](https://telegram.org).

**What you'll learn:** Engine directives, persistent defaults, and when to use which engine.

## Why multiple engines?

Different engines have different strengths:

| Engine | Good at | Unique features |
|-------|---------|----------------|
| **Claude Code** | Complex refactors, architecture, long context | Interactive permissions, plan mode, ask mode, diff preview, live sessions with background tasks, steer follow-ups, context % in the status line |
| **Codex** | Fast edits, shell commands, quick fixes | Reasoning levels per model, ChatGPT plan quota in `/usage`, device re-auth (`/auth codex`); on the opt-in app-server transport also approval cards, plan mode, steer, live sessions and context % ([Use Codex](../how-to/codex.md)) |
| **OpenCode** (1.x) | 75+ providers via Models.dev, local models | Broadest provider support, cost tracking, reasoning variants (`--variant`) |
| **Pi** | Multi-provider auth, conversational | Thinking levels (`--thinking`), context compaction shown |
| **Antigravity CLI** | Google's Gemini models (plus Claude and GPT models on some plans) | Permission modes (Workspace, Plan first, Ask me, Full access), effort levels per model, quota groups and AI credits in `/usage`; approval and question buttons and steer with Untether's agy plugin; opt-in live sessions |
| **Gemini CLI** ⚠️ | Deprecated — no longer supported | Approval mode (edit files or full access; its Read-only button still runs with full access), auto Pro/Flash routing, extensions |
| **AMP** ⚠️ | Deprecated — no longer supported | Mode selection (deep/free/rush/smart), rich permissions |

Gemini CLI and AMP are still included and still load and run, but are no longer supported (no bug fixes, no testing, and they may be removed in a future release) — don't start new work on them. Antigravity CLI, Gemini CLI's successor, is supported as its own `antigravity` engine from v0.36.1 — see [Use Antigravity CLI](../how-to/antigravity.md) and, for install and sign-in, [Switch engines](../how-to/switch-engines.md#antigravity-cli). See [Deprecated engines](https://github.com/littlebearapps/untether#deprecated-engines) in the README.

See the [engine compatibility matrix](../reference/runners/index.md#engine-compatibility) for a full feature-by-feature breakdown.

You might want Codex for quick tasks and Claude Code for deep work—without manually specifying every time.

## 1. One-off engine selection

Prefix any message with `/<engine>`:

!!! user "You"
    /claude refactor this module to use dependency injection

!!! user "You"
    /codex add a --verbose flag to the CLI

!!! user "You"
    /pi explain how the event loop works in this codebase

!!! user "You"
    /antigravity summarise what changed in the last commit

Antigravity CLI only runs where there is a project, because it edits files where it runs: bind the chat with `/ctx set <project>` or add a project directive (section 2).

<img src="../assets/screenshots/multi-engine-switch.jpg" alt="Engine switching — /claude then /codex in the same chat" width="360" loading="lazy" />

The engine only applies to that message. The response will have a resume line for that engine:

!!! untether "Untether"
    done · claude · 8s<br>
    `claude --resume abc123`

When you reply, Untether sees `claude --resume` and automatically uses Claude Code—you don't need to repeat `/claude`. Each engine has its own resume line: Codex shows `codex resume …` and Antigravity CLI shows `agy --conversation …`.

## 2. Engine + project + branch

Directives combine. Order doesn't matter:

!!! user "You"
    /claude /happy-gadgets @feat/di refactor to use dependency injection

Or:

!!! user "You"
    /happy-gadgets @feat/di /claude refactor to use dependency injection

Both do the same thing: run Claude Code in the `happy-gadgets` project on the `feat/di` branch.

!!! note "Directives are only parsed at the start"
    Everything after the first non-directive word is the prompt. `/claude fix /this/path` uses Claude Code with prompt "fix /this/path"—it doesn't try to parse `/this` as a directive.

## 3. Set a default engine for a chat

Use `/agent set` to change the default for the current scope:

!!! user "You"
    /agent set claude

Response:

!!! untether "Untether"
    chat default engine **set to** `claude`

Now all new conversations in this chat use Claude Code (unless you explicitly override with `/codex`).

Check the current default:

!!! user "You"
    /agent

Example response:

!!! untether "Untether"
    engine: **claude** (chat default)<br>
    model: **default** (no override)<br>
    reasoning: **default** (no override)<br>
    defaults: topic: none, chat: claude, project: none, global: codex<br>
    available: amp, antigravity, claude, codex, gemini, opencode, pi

<img src="../assets/screenshots/agent-resolution.jpg" alt="/agent command output showing engine resolution layers" width="360" loading="lazy" />

`available:` lists the engines that can run on this machine. Engines Untether supports but can't find are named after the list, as in the startup message, for example `available: claude, codex (not installed: amp, gemini)`.

Clear it:

!!! user "You"
    /agent clear

Response:

!!! untether "Untether"
    chat default engine **cleared**.

## 4. Defaults in topics

If you use Telegram forum topics, `/agent set` applies per-topic:

!!! user "You"
    topic: Backend work<br>
    /agent set claude

!!! user "You"
    topic: Quick fixes<br>
    /agent set codex

Each topic remembers its own default.

## 5. Per-project defaults

Set a default engine in your project config:

=== "untether config"

    ```sh
    untether config set projects.happy-gadgets.path "~/dev/happy-gadgets"
    untether config set projects.happy-gadgets.default_engine "claude"
    ```

=== "toml"

    ```toml
    [projects.happy-gadgets]
    path = "~/dev/happy-gadgets"
    default_engine = "claude"
    ```

Now `/happy-gadgets` tasks default to Claude Code, even if your global default is Codex.

## 6. Selection precedence

When Untether picks an engine, it checks (highest to lowest):

1. **Resume line** — replying to `claude --resume ...` uses Claude Code
2. **Explicit directive** — `/codex ...` uses Codex
3. **Topic default** — `/agent set` in this forum topic
4. **Chat default** — `/agent set` in this chat
5. **Project default** — `default_engine` in project config
6. **Global default** — `default_engine` at the top of `untether.toml`

This means: resume lines always win, then explicit directives, then the most specific default applies.

!!! note
    With `session_mode = "chat"`, stored sessions are per engine. Replying to a resume line for another engine runs that engine and updates its stored session without overwriting other engines.

!!! example
    Chat sessions with two engines (assume default engine is `codex`):

    1. You send: `fix the failing tests` -> bot replies with `codex resume A` (stores Codex session A).
    2. You reply to an older Claude Code message containing `claude --resume B` -> runs Claude Code and stores Claude Code session B.
    3. You send a new message (not a reply) -> auto-resumes Codex session A (default engine), Claude Code session B remains stored for future replies or defaults.

## 7. Practical patterns

**Pattern: Quick questions vs. deep work**

=== "untether config"

    ```sh
    # Global default for quick stuff
    untether config set default_engine "codex"

    # Project default for complex codebase
    untether config set projects.backend.path "~/dev/backend"
    untether config set projects.backend.default_engine "claude"
    ```

=== "toml"

    ```toml
    # Global default for quick stuff
    default_engine = "codex"

    # Project default for complex codebase
    [projects.backend]
    path = "~/dev/backend"
    default_engine = "claude"
    ```

Simple messages go to Codex. `/backend` messages go to Claude Code.

**Pattern: Topic per engine**

Create forum topics like "Claude Code work" and "Codex tasks", then `/agent set` in each:

!!! user "You"
    topic: Claude Code deep-dives<br>
    /agent set claude

!!! user "You"
    topic: Quick Codex fixes<br>
    /agent set codex

Drag tasks to the right topic and the engine follows.

**Pattern: Override for specific tasks**

Even with defaults, you can always override:

!!! user "You"
    /codex just add a print statement here

Works regardless of what the default is.

## Recap

| Want to... | Do this |
|------------|---------|
| Use an engine once | `/claude ...` or `/codex ...` |
| Set default for chat | `/agent set claude` |
| Set default for topic | `/agent set ...` in the topic |
| Set default for project | `default_engine = "..."` in config |
| Set global default | `default_engine = "..."` at top of config |
| Check current default | `/agent` |
| Clear default | `/agent clear` |

## You're done!

That's the end of the tutorials. You now know how to:

- ✅ Install and configure Untether
- ✅ Send tasks and continue conversations
- ✅ Cancel runs mid-flight
- ✅ Control agent actions with approval buttons
- ✅ Target repos and branches from chat
- ✅ Use multiple engines effectively

## Where to go next

**Want to do something specific?**

- [Enable forum topics](../how-to/topics.md) for organised threads
- [Transfer files](../how-to/file-transfer.md) between Telegram and your repo
- [Talk instead of typing](../how-to/voice-notes.md): send Telegram's dictation as text, or set up voice notes
- [Schedule tasks](../how-to/schedule-tasks.md) to run later

**Want to understand the internals?**

- [Architecture](../explanation/architecture.md) — how the pieces fit together
- [Routing and sessions](../explanation/routing-and-sessions.md) — how context resolution works
- [Specification](../reference/specification.md) — normative behaviour contracts

**Need exact syntax?**

- [Commands & directives](../reference/commands-and-directives.md)
- [Configuration](../reference/config.md)
