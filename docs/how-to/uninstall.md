# Uninstall Untether

## 1. Stop the service

If Untether is running as a systemd service, stop it first:

```sh
systemctl --user stop untether
systemctl --user disable untether
```

## 2. Remove Untether's agy plugin (Antigravity CLI only)

If you installed Untether's agy plugin for Antigravity CLI, remove it while the `untether` command still exists:

```sh
untether agy-gate uninstall
```

It refuses to remove a plugin folder that was edited since install, or one Untether didn't install; check what is
there, then add `--force` to remove it anyway.

Untether also keeps a no-shell agent for Antigravity's Workspace mode in agy's agent folder. It does nothing on its
own, but you can delete it:

```sh
rm -rf ~/.gemini/config/agents/untether-workspace/
```

## 3. Remove the CLI

=== "uv"

    ```sh
    uv tool uninstall untether
    ```

=== "pipx"

    ```sh
    pipx uninstall untether
    ```

## 4. Remove configuration and state

Untether stores all config and state in `~/.untether/` (or the path set by `UNTETHER_CONFIG_PATH`):

```sh
rm -rf ~/.untether/
```

This deletes:

| File | Contains |
|------|----------|
| `untether.toml` | Bot token, chat ID, engine settings, transport config |
| `*_state.json` | Chat preferences, session resume tokens, topic bindings |
| `active_progress.json` | Orphan message references (restart recovery) |
| `active_loops.json` | Pending Claude Code loop iterations (Loop mode) |
| `stats.json` | Per-engine run counts and usage statistics |
| `session_costs.json`, `session_quarantine.json` | Per-session cost baselines and quarantined Claude sessions |
| `daily_cost.json` | Today's running API cost total, used by `max_cost_per_day` and `/health` |
| `triggers_history.json`, `triggers_caps.json`, `triggers_runs.jsonl` (+ `.1`), `run_once_fired.json`, `run_once_pending.json` | Last-fired times for crons and webhooks, their daily run counts, the trigger run journal, spent `run_once` crons, `run_once` crons waiting on a send retry |
| `last_update_id.json`, `untether.lock` | Telegram update offset and the single-instance lock |
| `pending_finals.json` | Final answers whose send failed, waiting to be sent again |
| `claude_cancelled.json` | Claude conversations whose last prompt was cancelled before it was finished |
| `context_windows.json` | Context window sizes learned for Claude models, behind `N% ctx` |
| `antigravity_seen_config.json`, `antigravity_notices.json`, `antigravity_cancelled.json`, `antigravity_folders.json`, `antigravity_trust.json` | Antigravity: the agy project config each chat has seen, chats already shown the Google sign-in notice, conversations whose last prompt was cancelled before an answer, the folder each conversation started in, and configs a chat admin trusted for Ask me |

!!! warning "Bot token"
    `untether.toml` contains your Telegram bot token in plaintext. Deleting the file removes it from disk.

## 5. (Optional) Delete the Telegram bot

Removing Untether does not delete the Telegram bot itself. If you no longer need it:

1. Open Telegram and message [@BotFather](https://t.me/BotFather)
2. Send `/deletebot`
3. Select your bot from the list

## 6. (Optional) Remove agent CLIs

If you no longer need the agent CLIs that Untether wrapped:

```sh
npm uninstall -g @anthropic-ai/claude-code
npm uninstall -g @openai/codex
npm uninstall -g opencode-ai
npm uninstall -g @earendil-works/pi-coding-agent
npm uninstall -g @mariozechner/pi-coding-agent   # Pi's old package name, if you installed that one
npm uninstall -g @google/gemini-cli   # deprecated engine
npm uninstall -g @sourcegraph/amp     # deprecated engine
```

Antigravity CLI (`agy`) isn't an npm package: its installer put the binary in `~/.local/bin/agy`. Remove it as
Google's Antigravity documentation describes; agy keeps its own settings and sign-in under `~/.gemini/`.
