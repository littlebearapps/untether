# Agent preamble

Untether injects a context preamble at the start of the prompt for every new run (including a resumed session), telling the engine it's running via Telegram and requesting structured end-of-task summaries. Follow-ups and steers sent into a Claude session that is still open don't repeat it; the session already has it. This works across all engines (Claude Code, Codex, OpenCode, Pi, Antigravity CLI, and the deprecated Gemini CLI and Amp).

## What the default preamble does

The built-in preamble tells the agent:

1. **Context** — it's running via Untether on Telegram, and the user is on a mobile device
2. **Visibility constraints** — only final assistant text is visible; tool calls, thinking blocks, and terminal output are invisible to the user
3. **Summary format** — every response that completes work should end with a short structured summary (about 500–1,500 characters) including "Completed", "Next Steps", and "Decisions Needed" sections, plus how to send files back through the run's own outbox folder, `.untether-outbox/run-<hash>/` (the default text's `.untether-outbox`, or your `outbox_dir` wherever a custom `text` names it, is replaced with that folder; a custom `text` that doesn't name it leaves the run on the flat outbox, [#1594](https://github.com/littlebearapps/untether/issues/1594); this part is included even when `[transports.telegram.files] enabled = false`; use a custom `text` if you don't want it)
4. **Config changes** — Untether hot-reloads `untether.toml`, so the agent must not restart the Untether service after editing it (a restart from inside the session drops its own final answer)
5. **Plan mode** (Claude Code only) — the `ExitPlanMode` plan should be a 3–5 bullet summary, and the reply after approval a brief summary rather than a re-paste of the plan
6. **Questions** — Claude Code is told to use `AskUserQuestion` (or not to, when Ask mode is off), which Untether shows as buttons. Antigravity CLI, once [Untether's agy plugin](antigravity.md#telegram-questions-and-steer) is installed, is told the same about its own `ask_question` tool. Every other engine is told: "If you need clarification, say so in your final reply — the user will answer in their next message."

From v0.36.1 the built-in text depends on what the engine can do ([#1035](https://github.com/littlebearapps/untether/issues/1035)). Before that, every engine received Claude's `ExitPlanMode` and `AskUserQuestion` instructions, naming tools the other engines don't have. Claude's preamble is unchanged, and a custom `text` is still sent as written to every engine.

Two Codex cases get no preamble at all (v0.36.2, app-server transport): a plan-mode turn, because Codex's own plan template decides what the plan looks like, and a bare `/compact`, which must reach Codex as the command itself. Antigravity's `/compact` is passed through the same way.

This means agents naturally produce mobile-friendly summaries instead of expecting the user to read terminal output or file diffs.

## Disable the preamble

If you don't want Untether to inject any preamble:

=== "toml"

    ```toml
    [preamble]
    enabled = false
    ```

## Customise the preamble

Replace the default text with your own:

=== "toml"

    ```toml
    [preamble]
    enabled = true
    text = "You are running via Telegram. Keep responses concise and use bullet points."
    ```

Set `text` to your custom string. When `text` is `null` (the default), Untether uses the built-in preamble. Setting `text` to an empty string (`""`) effectively disables the preamble while keeping the `enabled` flag on.

## Configuration reference

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| `enabled` | bool | `true` | Inject preamble into prompts |
| `text` | string or null | `null` | Custom preamble text; `null` uses the built-in default |

## Ask mode interaction

Untether appends one more line to the preamble, the built-in one or your own `text`. For Claude Code, and Antigravity CLI with Untether's agy plugin, unless ask mode is turned off in `/config`, the line encourages the agent to use `AskUserQuestion` (agy: `ask_question`) with structured options; with ask mode off it tells the agent not to ask and to proceed with defaults instead. Every other engine gets the "say so in your final reply" line instead, since it has no question buttons.

## Hook awareness

Claude Code plugins can install hooks that fire at session end (Stop hooks). In a terminal, these are harmless — the user can scroll up. But in Telegram, only the final assistant message is visible. If a Stop hook causes Claude to spend its final response addressing hook concerns, the user's actual content is lost.

Untether addresses this in three ways:

1. **Preamble guidance** — the default preamble includes: "If hooks fire at session end, your final response MUST still contain the user's requested content. Hook concerns are secondary."

2. **`UNTETHER_SESSION` env var** — the Claude runner sets `UNTETHER_SESSION=1` in the subprocess environment. Well-behaved Claude Code plugins check for this variable and skip blocking hooks in Telegram sessions. For example, [PitchDocs](https://github.com/littlebearapps/lba-plugins) context-guard detects `$UNTETHER_SESSION` and allows the session to stop without blocking.

3. **Keeping the answer** ([#1375](https://github.com/littlebearapps/untether/issues/1375)) — when a Stop hook continues the turn anyway (`additionalContext`, `decision: "block"` or exit 2) and Claude writes a new last message, Untether shows the answer Claude wrote before the hook, a blank line, then the follow-up. Runs without hook events (`[watchdog] hold_for_async_hooks = false`, or a CLI without `--include-hook-events`) behave as before.

!!! tip "For plugin authors"
    If your Claude Code plugin includes Stop hooks, add an early exit for Untether sessions:

    ```bash
    # Skip blocking in Untether sessions — Stop hook blocks displace
    # user-requested content in the Telegram final message.
    [ -n "${UNTETHER_SESSION:-}" ] && echo '{}' && exit 0
    ```

    Untether now keeps the answer written before your hook continued the turn (point 3 above), but the skip is still kinder to the reader: the final otherwise ends with your hook's chore.

    This is not a security bypass — it simply prevents your hook from interfering with Telegram's single-message output model. See the [interference audit](../audits/pitchdocs-context-guard-interference.md) for a detailed case study.

## Related

- [Configuration reference](../reference/config.md) — full `[preamble]` config
- [Inline settings](inline-settings.md) — `/config` toggles including ask mode
- [Environment variables](../reference/env-vars.md) — `UNTETHER_SESSION` and other env vars
