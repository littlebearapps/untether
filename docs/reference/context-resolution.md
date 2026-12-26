# Context resolution

This page documents how Untether resolves **run context** (project, worktree/branch, engine) from messages.
For step-by-step usage, see [Projects](../how-to/projects.md) and [Worktrees](../how-to/worktrees.md).

## Overview

Projects let you give a repo an alias (used as `/alias` in messages) and opt into
worktree-based runs via `@branch`.

- If no projects are configured, Untether runs in the startup working directory.
- If a project is configured, `@branch` resolves/creates a git worktree and runs
  the task in that worktree.
- Progress/final messages include a `dir:` footer when project context is active.

## Config schema (relevant subset)

All config lives in `~/.untether/untether.toml`.
See [Config](config.md) for the full reference.

=== "untether config"

    ```sh
    untether config set default_engine "codex"
    untether config set default_project "z80"
    untether config set transport "telegram"
    untether config set transports.telegram.bot_token "..."
    untether config set transports.telegram.chat_id 123
    untether config set projects.z80.path "~/dev/z80"
    untether config set projects.z80.worktrees_dir ".worktrees"
    untether config set projects.z80.default_engine "codex"
    untether config set projects.z80.worktree_base "master"
    untether config set projects.z80.chat_id -123
    ```

=== "toml"

    ```toml
    default_engine = "codex"       # optional
    default_project = "z80"        # optional
    transport = "telegram"         # optional, defaults to "telegram"

    [transports.telegram]
    bot_token = "..."              # required
    chat_id = 123                  # required

    [projects.z80]
    path = "~/dev/z80"             # required (repo root)
    worktrees_dir = ".worktrees"   # optional, default ".worktrees"
    default_engine = "codex"       # optional, per-project override
    worktree_base = "master"       # optional, base for new branches
    chat_id = -123                 # optional, project chat id
    ```

Legacy config note: top-level `bot_token` / `chat_id` are auto-migrated into
`[transports.telegram]` on startup.

Note on `worktrees_dir`:

- The default `.worktrees` lives inside the repo root. You'll see it as an
  untracked directory (with nested git worktrees) unless you ignore it.
- Options:
  - add `.worktrees/` to your repo `.gitignore`, or
  - set `worktrees_dir` to a path outside the repo (e.g. `~/.untether/worktrees/<alias>`).
  - add it to `.git/info/exclude` if you prefer a local-only ignore.

Validation rules:

- `projects` is optional.
- Each project entry must include `path` (string, non-empty).
- `default_engine` must be an available engine id (it defaults to `"codex"`); an unknown value is a startup error.
- The project rules below don't stop startup: a project that breaks one is **skipped** and logged
  (`project.skipped.*`), and the rest still load.
    - Project aliases can't collide (case-insensitively) with engine ids or reserved chat commands
      (`cancel`, `continue`, `file`, `new`, `agent`, `model`, `reasoning`, `trigger`, `topic`, `ctx`), or with each other.
    - A per-project `default_engine` must be an available engine id.
    - `projects.<alias>.chat_id` must be unique and must not match `transports.telegram.chat_id`.
- `default_project` must match a loaded project alias; otherwise it's ignored and logged
  (`projects.config.invalid_default_project`).
- `transport` defaults to `"telegram"` when omitted; override per-run with `--transport`.

## `untether init`

`untether init <alias>` registers the current repo as a project alias.

Important behaviour:

- The stored `path` is the **main checkout** of the repo, even if you run
  `untether init` inside a worktree. Untether resolves the repo root via the git
  common dir and writes that path to `[projects.<alias>].path`.
- `worktree_base` is set from the current repo using this resolution order:
  `origin/HEAD` → current branch → `master` → `main`.

## Directives and context resolution

Untether parses the first non-empty line of a message for a directive prefix.

Supported directives:

- `/<engine-id>` or `/<engine-id>@bot`: chooses the engine
- `/<project-alias>`: chooses a project alias
- `@branch`: chooses a git branch/worktree

Rules:

- Directives must be a contiguous prefix of the line; parsing stops at the first
  non-directive token.
- At most one engine directive, one project directive, and one `@branch` are
  allowed (duplicates are errors).
- A name that could be a Telegram username (4–32 letters, digits or `_`, starting with a
  letter, such as `@develop` or `@alice`) is read as a mention unless the branch already exists or you
  put `/<project>` first (`/myproj @develop`). A leading mention, such as the
  `@untether_bot` that addresses the bot in a `/listen mentions` group, is dropped from
  the prompt ([#1278](https://github.com/littlebearapps/untether/issues/1278),
  [#1383](https://github.com/littlebearapps/untether/issues/1383)).
- If you reply to a message whose `🏷` line has a `dir:` part, Untether **ignores new
  directives** and uses that project.

## Context footer (`dir:`)

When a run has project context, Untether appends a footer as part of the `🏷` info line:

- With branch: `dir: <project> @<branch>`
- Without branch: `dir: <project>`

When you reply to a message, Untether reads its last `🏷` line, and the project there takes
precedence over new directives. A `dir:` line anywhere else, such as in YAML the agent wrote, is
ignored, and so is a `🏷` or `↩️` line the agent quoted in the middle of its answer ([#1828](https://github.com/littlebearapps/untether/issues/1828)).
With `[footer] show_info_line = false`, or **🏷 Info line** off in `/config`
for the engine that wrote the message (it is saved per engine)
([#243](https://github.com/littlebearapps/untether/issues/243)), messages carry no
`dir:` line, and Untether doesn't read one from the message you reply to: any `dir:`
there may be text the agent wrote. If the message shows a resume line, the reply goes back
to the project and branch that session last ran in, from Untether's own record. The record
covers sessions run in the same chat and is kept in memory, so it is lost at a restart. In
every other case the reply resolves like any other message in that chat or topic (steps 2
onwards below), even if the message was sent while the line was on.
For backwards compatibility, Untether also accepts the older `ctx:` format when parsing replies,
if the message has no `🏷` line and the project exists.

When a message arrives in a chat whose `chat_id` matches `projects.<alias>.chat_id`,
Untether defaults the project context to that alias unless a reply `dir:` or explicit
`/<project-alias>` directive is present.

In non-topic chats, `/ctx` can bind a chat context. That bound context is treated as
ambient and takes precedence over the default project mapping until cleared.
In a forum topic, the context bound with `/topic` (merged with the chat's project) is the
ambient context instead.

Precedence, highest first:

1. the `dir:` (or older `ctx:`) footer of the replied-to message
2. `/<project-alias>` and `@branch` directives
3. the ambient context (topic binding, else `/ctx` binding)
4. the chat's project (`projects.<alias>.chat_id`), else `default_project`

An `@branch` on its own keeps the project from the ambient context or default; an ambient
branch only applies when the resolved project matches the ambient project.

## Worktree resolution

When `@branch` is present and names the branch already checked out in `<project.path>`,
Untether runs in the main checkout. Otherwise:

```
worktrees_root = <project.path> / <worktrees_dir>
worktree_path = worktrees_root / <branch>
```

Branch validation:

- Must be non-empty
- Must not start with `/`
- Must not contain `..` path segments
- May include `/` (nested directories)
- The resolved worktree path must stay within `worktrees_root`

Worktree creation rules:

1) If `worktree_path` exists:
   - It must be a git worktree or Untether errors.
2) If it does not exist:
   - If local branch exists: `git worktree add <path> <branch>`
   - Else if remote `origin/<branch>` exists:
     `git worktree add -b <branch> <path> origin/<branch>`
   - Else:
     `git worktree add -b <branch> <path> <base>`

Base branch selection:

1) `projects.<alias>.worktree_base` (if set)
2) `origin/HEAD` (if present)
3) current checked out branch
4) `master` if it exists
5) `main` if it exists
6) otherwise error

When `@branch` is omitted:

- Untether runs in `<project.path>` (the main checkout).

## Sessions and follow-ups

Context decides *where* a run happens; the conversation scope decides *which session* a
message continues when it carries no resume line.

- A reply to a message with a resume line continues that session (the resume line wins over
  any stored session). A reply to a progress message whose run is still going queues behind
  that run.
- **Forum topics** (`[transports.telegram.topics] enabled = true`): each topic stores its own
  session per engine.
- **`session_mode = "chat"`**: sessions are stored per scope and engine — per chat in a private
  chat's main thread, per topic in a private chat's topics
  ([#734](https://github.com/littlebearapps/untether/issues/734)), and per sender in a group
  without topics. The topic store wins when both apply. The stored session belongs to the
  chat's own context (its `/ctx` binding, else its project, else `default_project`): a
  message whose `/<project>` or `@branch` directive, or replied-to `dir:` line, picks
  another project or branch starts a fresh session there and leaves the stored one as it
  was ([#1269](https://github.com/littlebearapps/untether/issues/1269)). The same goes for a
  voice message, and `/continue` into another project or branch also leaves the stored session
  alone ([#1755](https://github.com/littlebearapps/untether/issues/1755)). Reply to that run's
  final to carry on in it.
- **`session_mode = "stateless"`** (default): without topics, each message starts a new session
  unless it carries or replies to a resume line.

**Follow-up mode** ([#775](https://github.com/littlebearapps/untether/issues/775), Claude Code, Codex on the app-server transport, and Antigravity CLI with Untether's agy plugin)
decides what a message sent while a run is active does: `queue` waits for the running turn to end,
`steer` writes it into the running session. It resolves in this order:

1. the topic's setting (`/steer` / `/queue` with no text, or `/config`)
2. the chat's setting
3. `[transports.telegram] followup_mode`
4. `queue`

## Examples

Start a new thread in a worktree:

```
/z80 @feat/streaming fix flaky test
```

Reply to a progress message to continue in the same context:

```
dir: z80 @feat/streaming
```
