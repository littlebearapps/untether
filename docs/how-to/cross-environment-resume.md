# Cross-environment resume

Resume a coding session you started in your terminal — from Telegram, while away from your desk.

## How it works

Each engine CLI stores sessions per directory. Untether projects map to directories. `/continue` tells the engine to resume the most recent session in the project directory, regardless of whether it was started from Untether or directly in the CLI. Most recent means the one with the latest message, so another chat on the same project can hold it.

## Prerequisites

1. **Same directory** — the Untether project must point to the same directory as the CLI session. Register it with `untether init`.
2. **Session finished** — the CLI session must have completed (or been stopped). You cannot resume a session that is still actively running in another process.

## Usage

```text
/continue                           # resume with no new prompt
/continue add tests for the auth    # resume with a follow-up prompt
```

## Example workflow

1. On your laptop, start a coding session:

    ```sh
    cd ~/myproject
    claude "refactor the auth module"
    ```

2. The session finishes (or you stop it). You leave the house.

3. On your phone, open Telegram and go to the chat bound to `~/myproject`:

    !!! user "You"
        /continue now add tests for the refactored code

4. Untether finds the most recent Claude session in `~/myproject` and resumes it with your new prompt.

## Engine support

| Engine | Supported | CLI flag used | Notes |
|--------|:---------:|---------------|-------|
| Claude Code | ✅ | `--resume=<id>` | Untether looks up the session with the latest message in this directory. Claude's own `--continue` takes the one that was closed last, which can be another chat's older one ([#1936](https://github.com/littlebearapps/untether/issues/1936)) |
| Codex CLI | ✅ | `resume --last` | Tested, works reliably |
| Gemini CLI | ⚠️ | `--resume latest` | Deprecated; individual Google accounts can no longer sign in |
| OpenCode | ✅ | `--continue` | Tested via dev bot; requires latest OpenCode version |
| Pi | ✅ | `--continue` | Requires `provider` config for OAuth subscriptions (see below) |
| Antigravity CLI | ✅ | `--conversation=<id>` | Untether looks up the last conversation run from this exact project directory and resumes it by id. agy's own `--continue` isn't used, because it can also pick a conversation from a parent or child directory ([#1039](https://github.com/littlebearapps/untether/issues/1039)). With no conversation for this directory, nothing is started. agy records a terminal session as it starts and exits, not per message, so exit it before you send `/continue`. With live sessions on, a terminal run within about a minute of an answer in Telegram can still be skipped: agy records the Telegram conversation again when its session closes. `/continue` then goes on in the latest Telegram conversation of the project; to pick the terminal's, send its resume line (`agy --conversation <id>`) ([#1936](https://github.com/littlebearapps/untether/issues/1936)) |
| Amp | — | N/A | Deprecated; requires explicit thread ID, no "most recent" mode |

### Pi provider configuration

Pi stores OAuth subscription credentials under provider names like `openai-codex`, but its `--print` mode defaults to the `openai` API key provider. To use your ChatGPT subscription with `/continue`, set the provider in your Untether config:

```toml
[engines.pi]
provider = "openai-codex"
```

Or for Gemini CLI subscriptions: `provider = "google-gemini-cli"`.

## Handoff mode: terminal-first workflow

If you use **handoff mode** (`session_mode = "stateless"`), every Telegram message starts a fresh run and the resume line is always visible. This is designed for developers who switch between Telegram and terminal:

```mermaid
sequenceDiagram
    participant T as Telegram
    participant B as Bot
    participant CLI as Terminal
    T->>B: fix the auth bug
    B->>T: done + codex resume abc123
    Note over T: Copy resume line
    CLI->>CLI: codex resume abc123
    Note over CLI: Continue in terminal
    CLI->>CLI: (make more changes)
    Note over T: Later, from mobile...
    T->>B: /continue check if tests pass
    Note over B: Picks up latest CLI session
    B->>T: done + codex resume def456
```

**The workflow:**

1. Send a task from Telegram while away from desk
2. Bot completes it and shows `codex resume abc123`
3. Back at desk: paste `codex resume abc123` in terminal to continue with full IDE context
4. Later, from mobile: use `/continue` to pick up where the terminal left off

This works because resume tokens are stored per-directory, not per-transport. Both Telegram and terminal sessions use the same underlying engine session store.

## Tips

- After a `/continue`, Untether tracks the real session it resumed, so your next message (or a reply to the result) carries on in that session as usual. Before v0.36.0 a Claude `/continue` could leave the session half-registered, so the next resume waited 30 seconds and then started fresh ([#816](https://github.com/littlebearapps/untether/issues/816), [#817](https://github.com/littlebearapps/untether/issues/817)).
- Codex reports token usage as a running total for the thread. When you `/continue` a thread that Untether hasn't seen before, the footer can't tell how much of that was this run, so it is labelled `· thread total` ([#419](https://github.com/littlebearapps/untether/issues/419)).

- Use `/new` first if you want to clear any stored Untether session before continuing a CLI session.
- With Codex, OpenCode and Pi, send it when no run is active in the project. While one is, in this chat or another, `/continue` is refused with `⏳ Another run is still active in this project…` and nothing is sent: the most recent session is the one being worked on, and two runs on one session lose a turn ([#1931](https://github.com/littlebearapps/untether/issues/1931)). If that run, or the open Codex session it's in, was itself started with `/continue`, yours isn't refused: it shows as queued, from any chat, and starts once that session has finished its turn and closed. One in another project waits then too. A normal message in that session goes before a waiting `/continue`, also when you sent it later; the `/continue` is then refused as above, so send it again afterwards. Claude and Antigravity refuse it only while that session itself is in use. A normal message waits its turn instead. Right behind a `/continue` that hasn't said after 30 seconds which session it opened, it's refused with the same text, as it may be for that session.
- If the most recent session in the directory was an Untether session (not a CLI one), `/continue` will resume that instead. To target a specific older session, use [reply-to-continue](../explanation/routing-and-sessions.md) instead.

## Related

- [Chat sessions](chat-sessions.md) — auto-resume within the same chat
- [Routing & sessions](../explanation/routing-and-sessions.md) — all four continuation methods
- [Commands & directives](../reference/commands-and-directives.md)
