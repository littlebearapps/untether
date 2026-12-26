# Model and reasoning overrides

Untether lets you override which model the agent uses and its reasoning level, per chat or per engine — all from [Telegram](https://telegram.org), without editing config files or restarting.

## Check current model

Send `/model` to see the override for the current engine and where it comes from:

```
/model
```

!!! untether "Untether"
    engine: claude (chat default)

    model: **sonnet** (chat default)

    defaults: topic: none, chat: sonnet

    available engines: antigravity, claude, codex, opencode, pi (not installed: amp, gemini)

`available engines` lists only the engines that can run on this host; any that aren't installed or failed to load follow in brackets ([#1165](https://github.com/littlebearapps/untether/issues/1165)).

`model: **default** (no override)` means no chat or topic override is set, so the engine uses its own default (see the resolution order below).

## Set a model override

Use `/model set` to override the model for the current engine:

```
/model set sonnet
```

To target a specific engine, include the engine name:

```
/model set claude opus
```

The override applies to the current chat (or topic, if you're in a forum thread).

A model id can't start with a dash or contain spaces or control characters: `/model set` refuses such a value, and so does a run that gets one from a cron or `untether.toml` ([#1034](https://github.com/littlebearapps/untether/issues/1034)).

!!! note "OpenCode: use provider/model format"
    OpenCode requires the `provider/model` format for model overrides (e.g. `openai/gpt-5.5`, `anthropic/claude-sonnet-5-5`). Using just the model name will fail. Example: `/model set opencode openai/gpt-5.5`. To pick from a list instead, open `/config` → ⚙️ Engine & model → **Choose model** ([#512](https://github.com/littlebearapps/untether/issues/512)). It sets the chat's model; for a topic of its own, use `/model set` in the topic.

## Clear model override

Remove the override to revert to the default:

```
/model clear
```

To clear the override for a specific engine:

```
/model clear claude
```

The reply tells you what the next run gets:

- **A model is configured for the engine** (`model` in its `untether.toml` table, or a chat override under the topic override you cleared): Untether passes that model on every run, resumed ones included, and the reply names it. Like `/model set`, it also offers `/new` for a clean start, since a resumed session can keep the model it was using (Pi stores it in its session file) ([#1155](https://github.com/littlebearapps/untether/issues/1155)).
- **Nothing is configured:** the engine decides. A resumed session may stay on the model it was using: Claude Code and Pi keep the session's model. Codex is different: Untether reads the model from Codex's own config and passes that when it resumes a session, so the session goes back to it. If that model isn't set or can't be read, the session may keep the one it was using ([#1747](https://github.com/littlebearapps/untether/issues/1747)). Run `/new` to start a fresh session on the engine's default ([#998](https://github.com/littlebearapps/untether/issues/998)).

## Set reasoning level

Some engines support reasoning levels that control how much thinking the model does before responding. Use `/reasoning set`:

```
/reasoning set high
```

Valid levels depend on the engine:

- **Claude Code**: `low`, `medium`, `high`, `xhigh`, `max` (passed as `--effort`)
- **Codex CLI**: the levels the chat's model lists — `low`, `medium`, `high`, `xhigh`, on most models `max` and `ultra`, and `persistent` on GPT-6.3 Astra — see [Codex reasoning](#codex-reasoning)
- **Antigravity CLI**: `low`, `medium`, `high`, `xhigh`, `max` (passed as `--effort`), narrowed to what the chat's model accepts — see [Antigravity effort](#antigravity-effort)
- **Pi**: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (passed as `--thinking`). If your model id also ends in a thinking suffix (`sonnet:high`), the level you set here wins: Pi gives `--thinking` precedence ([#1519](https://github.com/littlebearapps/untether/issues/1519)).
- **OpenCode**: a model variant (passed as `opencode run --variant`). Variant names depend on the provider and model, so Untether suggests the common ones (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`) and passes any other name through unchecked. A name can't contain spaces or start with a dash. OpenCode decides what an unknown variant does for your model ([#1519](https://github.com/littlebearapps/untether/issues/1519)).

`minimal` was removed for Codex in v0.36.0: no current Codex model supports it, and it fails alongside Codex's default web search. A saved `minimal` is ignored with a one-line note on each run, and the run uses the engine default until you pick another level.

The deprecated Gemini CLI and Amp ignore this setting.

### Codex reasoning

Codex models don't all offer the same levels. When you open `/config` → **Reasoning** in a Codex chat, Untether asks Codex which levels the chat's model lists (this uses no tokens and is reused for an hour) and shows those buttons with Codex's own description of each, plus where the model comes from: this chat, your Codex config, or Codex's default ([#846](https://github.com/littlebearapps/untether/issues/846)). If Codex can't be asked, the page shows the usual four (`low` to `xhigh`) with a note.

- **max** is the deepest single-agent reasoning. **ultra** is "maximum reasoning with automatic task delegation": Codex may start sub-agents for the task, so it is the slowest level and uses your plan fastest. **persistent** is Codex's "keep working on long-running tasks" mode (GPT-6.3 Astra, codex-cli 0.177.3+): Codex keeps going after the first good result, so a single run can last hours and use a lot of your plan. These appear only on models that list them.
- **Default** is your Codex config's `model_reasoning_effort` when the model supports it, otherwise the model's own default.
- If a saved level isn't one the model lists (for example `ultra` after switching to a model without it), the run drops it with a one-line note and uses the default.
- `/reasoning`, `/reasoning set` and the `/config` buttons use the same list. A level the model doesn't have is refused with the levels it does have, instead of being saved and then ignored ([#1700](https://github.com/littlebearapps/untether/issues/1700)). If Codex can't be asked, or doesn't list your model (a custom provider, say), only the usual four can be set here; for another level, set `model_reasoning_effort` in your Codex config and clear the override with `/reasoning clear`.

### Antigravity effort

Antigravity models don't all take the same levels: Gemini 4 Neon and Hydrogen accept `low` to `xhigh`, Gemini 4 Carbon `low` to `high`, and some models have a fixed effort. When you open `/config` → **Effort** in an Antigravity chat, Untether asks agy which levels the chat's model accepts (this uses no tokens) and shows only those buttons. A fixed-effort model shows none. If agy can't be asked, the page shows `low`, `medium` and `high` with a note.

- If a saved level isn't one the model accepts, that run drops it and shows `⚠️ Effort high isn't available for <model>, so agy used its default`.
- `/reasoning` shows and accepts the same levels as the page ([#1700](https://github.com/littlebearapps/untether/issues/1700)).
- Untether learns a model's levels when you open the Effort page, use `/reasoning` or set a level. On a model you switched to without doing that, a level the model refuses makes the run fail with `That effort level isn't available for this Antigravity model — pick another in /config → Effort, or use a model id without an effort suffix.` Open the page once (or send `/reasoning`), or clear the level with `/reasoning clear`.
- A model id that already names its effort (ending `-low`, `-medium` or `-high`, as `agy models` lists them) fixes the level, and Untether doesn't pass `--effort` with it. The id without the suffix (for example `gemini-4-hydrogen`) takes the level from `/config` → **Effort**; with no level set, agy 1.3.4 and newer use the model's default level. Older agy (1.3.1 to 1.3.3) refuses such a model without a level, and the run stops with `That model needs an effort level — agy offers low, medium, high. Set one with /reasoning set <level> or in /config → Effort, then send your message again.`
- The footer shows what was used: model · effort · mode.

## Per-engine reasoning

Target a specific engine with the engine name:

```
/reasoning set claude high
```

## Clear reasoning

Remove the reasoning override:

```
/reasoning clear
```

Or for a specific engine:

```
/reasoning clear claude
```

## View full resolution

Use `/agent` to see how all configuration layers resolve for the current scope:

```
/agent
```

The resolution order for model and reasoning is (highest priority first):

1. **Cron override** — a `[[triggers.crons]]` entry's own `model` / `reasoning`, for that scheduled run only ([#743](https://github.com/littlebearapps/untether/issues/743); see [Schedule tasks](schedule-tasks.md#pick-a-model-per-cron))
2. **Topic override** — set via `/model set` or `/reasoning set` in a forum topic
3. **Chat default** — set via `/model set` or `/reasoning set` in a private or group chat
4. **Engine config** — `model` under `[engines.claude]`, `[engines.opencode]`, `[engines.pi]` or `[engines.antigravity]` in `untether.toml` (Codex takes its model and default reasoning from its own `~/.codex/config.toml` or `profile`, read through Codex itself; there is no `untether.toml` default for either)
5. **CLI default** — whatever the engine CLI picks on its own

There is no per-project model setting; projects only pick a `default_engine`.

!!! tip "Quick check"
    `/agent` shows the effective engine, model, and reasoning for the current context, including which layer each setting comes from.

## Admin-only in groups

In group chats, model and reasoning changes require **admin** or **creator** status. This prevents non-admin members from switching to expensive models or changing settings that affect everyone in the group.

## Related

- [Switch engines](switch-engines.md) — change which engine handles messages
- [Commands & directives](../reference/commands-and-directives.md) — full command reference
- [Configuration](../reference/config.md) — config reference for model and reasoning settings
