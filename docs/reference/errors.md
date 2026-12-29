# Error Reference

When an engine fails, Untether scans the error message and shows an actionable recovery hint above the raw error. The raw error is wrapped in a code block for visual separation.

This page lists all recognised error patterns grouped by category, in the order they are checked. Hints are matched by substring (case-insensitive) — first match wins, so the order is part of the behaviour.

When no pattern matches, the card still ends with a next step: *Send your message again. If it keeps failing, /new starts a fresh session — or /export this chat and report it.* A card that says the saved session was just cleared skips this line, because that notice already says your next message starts a new session, and so does a deliberate stop (Codex's 🛑 Stop on an approval card already says what to do next) ([#1196](https://github.com/littlebearapps/untether/issues/1196)). So does an error Untether wrote with its own next step, where resending wouldn't help: any refusal before a run starts (a refused model or session id, the RAM or concurrency guard, an unsupported CLI version), OpenCode's auto-rejected permission, Antigravity's sign-in, account, quota, approvals and time-limit cards ([#1439](https://github.com/littlebearapps/untether/issues/1439)).

## Message style guide

Every error, warning and maintenance notice Untether shows follows these rules ([#1196](https://github.com/littlebearapps/untether/issues/1196)).

**Pass through or explain.** If the engine's own error is already clear (a Claude Code or `agy` usage-limit message, Codex's own wording), show it as it is. If it's cryptic (an exit code, a JSON blob, a provider error code), add a plain-English hint above it and keep the raw text in the code block below.

**Every error names a next step.** Say which of these applies:

- **Just continue:** send your message again, perhaps after a wait (rate limits, short network errors, the RAM guard).
- **Start fresh:** the session can't be resumed, so send `/new`, and say why.
- **Act elsewhere:** sign the engine CLI in on the host, edit `untether.toml`, change a setting in `/config`, or upgrade the engine.
- **Report it:** when it really is a bug, point to `/export` and the issue tracker.

A bare "retry" isn't a next step: say who retries and how. `tests/test_error_next_steps.py` checks every hint for one.

**Template:** what happened, then why (only if it helps), then what to do. One or two short sentences.

**Same signs everywhere:** 🛑 blocked, ⚠️ warning, ❌ failed, ⏳ waiting, 💡 the hint line.

**No internal names.** No Python class names, module names, reason codes, pids or issue numbers. Name a config key only when the user has to edit it, together with the file it lives in (`max_turns` in `untether.toml`). Reason codes go to the logs.

**Australian English** (cancelled, recognise, behaviour).

**Never leak secrets.** An engine error shown on a card has URL userinfo and query values masked, and credential-shaped tokens (`sk-…`, `Bearer …`, `api_key=…`, bot tokens…) replaced with `[secret]` (`utils/error_display.redact_error_secrets`, which runs the pattern set it shares with the log redactor, `logging.redact_secrets`, #1599). Command replies quote an error only through `user_safe_error` (paths, URLs and secrets removed, length capped) or, when the user must fix a path (a project or `@branch` error), `redact_error_secrets` (secrets masked, paths kept), and `agy` text only through `redact_agy_text`. Every tool row on a progress card goes through `redact_error_secrets` in `markdown.py`, before it is shortened (mask before any cut: half a key matches no pattern), except an approval that is still waiting ([#1774](https://github.com/littlebearapps/untether/issues/1774)).

## Engine end-of-life and CLI flag drift

These are checked first. The end-of-life patterns must outrank the generic `invalid_request_error` pattern, which AMP's `426` payload would otherwise match with a misleading hint ([#721](https://github.com/littlebearapps/untether/issues/721)); the Codex retired-setting pattern must outrank the generic `no longer supported` fallback, which would otherwise blame the client version ([#830](https://github.com/littlebearapps/untether/issues/830)).

| Pattern | Hint | Engines |
|---------|------|---------|
| `ineligibletiererror` / `gemini code assist for individuals` | Gemini CLI is end-of-life for individual and free Google accounts (18 June 2026). The `gemini` engine is deprecated in Untether — switch engines via /config, or migrate to Antigravity CLI (antigravity.google). | Gemini (deprecated) |
| `this version of amp is no longer supported` | AMP is refusing this client version. Run `amp update` to upgrade. The `amp` engine is deprecated in Untether and may stop working again without notice. | AMP (deprecated) |
| `is no longer supported; remove this setting` | A setting in your Codex config (`~/.codex/config.toml`, a `--profile` file, or `[engines.codex] extra_args`) is no longer supported by the installed Codex CLI — remove the key the error names. | Codex |
| `' for '--` / `a value is required for '--` / `error: unexpected argument '-` | The engine CLI rejected a command-line flag — this Untether version may not match the installed CLI. Update Untether, and report it if the problem persists. | Codex (clap argv errors) |
| `flags provided but not defined` | The engine CLI rejected a command-line flag — this Untether version may not match the installed CLI. Update Untether, and report it if the problem persists. | Antigravity (agy argv errors) |
| `no longer supported` | The engine CLI reports that this client version or account tier is no longer supported by its provider. Update the CLI, or switch engines via /config. | All |

## Authentication

| Pattern | Hint | Engines |
|---------|------|---------|
| `isn't signed in on this host` | Run `agy` once in a terminal on the host to sign in, then send your message again. On a server, the Gemini API key route (`modelProvider: "gemini"` + `GEMINI_API_KEY`) or Enterprise ADC (`AGY_ADC_AUTH=true`) avoids interactive sign-in. | Antigravity |
| `access token could not be refreshed` | Run `codex login --device-auth` to re-authenticate. | Codex |
| `log out and sign in again` | Run `codex login` to re-authenticate. | Codex |
| `no api key found for` | Pi has no API key or sign-in for that model's provider on this host. Sign in there (run `pi`, then `/login`), or set the provider's key variable (such as `MISTRAL_API_KEY`) for the Untether service — or use `/model clear` to go back to Pi's default model ([#1687](https://github.com/littlebearapps/untether/issues/1687)). | Pi |
| `anthropic_api_key` | Check that ANTHROPIC_API_KEY is set in your environment. | Claude, Pi |
| `openai_api_key` | Check that OPENAI_API_KEY is set in your environment. | Codex, OpenCode |
| `google_api_key` | Check that your Google API key is set in your environment. | Gemini |
| `authentication_error` | API key is invalid or expired. Check your API key configuration. | Claude, Pi |
| `invalid_api_key` / `api_key_invalid` / `incorrect api key provided` | API key is invalid or expired. Check your API key configuration. | All |
| `invalid x-api-key` | API key is invalid or expired. Check your API key configuration. | Claude |

## Subscription and billing

| Pattern | Hint | Engines |
|---------|------|---------|
| `out of extra usage` | Subscription usage limit reached — wait for the reset window, then resume. | Claude |
| `hit your limit` | Subscription usage limit reached — wait for the reset window, then resume. | Claude |
| `insufficient_quota` | OpenAI billing quota exceeded. Check platform.openai.com and add credits. | Codex, OpenCode |
| `exceeded your current quota` | OpenAI billing quota exceeded. Check platform.openai.com and add credits. | Codex, OpenCode |
| `billing_hard_limit_reached` | OpenAI billing hard limit reached. Increase your spend limit. | Codex, OpenCode |
| `resource_exhausted` | Google API quota exhausted. Check console.cloud.google.com. | Gemini |
| `switch to another model` / `switch models with /model` | Claude Code can't use this model right now (its usage limit or credits). Pick another model with /model, or wait for the reset ([#1439](https://github.com/littlebearapps/untether/issues/1439)). | Claude |
| `limit · resets` | Subscription usage limit reached — wait for the reset window, then resume (Claude's weekly and session limits). | Claude |
| `usage limit` | The usage limit on this account is reached. Wait for it to reset, or switch model with /model or engine with /config, then send your message again ([#1783](https://github.com/littlebearapps/untether/issues/1783)). | All, mostly Pi and OpenCode |
| `insufficient balance` / `credit balance is too low` | Your account with the model's provider is out of credit. Add credit there, or pick another model with /model, then send your message again ([#1783](https://github.com/littlebearapps/untether/issues/1783)). | All |
| `quota is used up` | /usage shows each quota group and when it resets. | Antigravity |
| `ai credits balance is too low` | /usage shows each quota group and when it resets. | Antigravity |

## API overload and server errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `overloaded_error` | Anthropic API is overloaded — temporary. Try again in a few minutes. | Claude |
| `api error: overloaded` / `is overloaded` / `"overloaded"` | The API server is overloaded — temporary. Try again in a few minutes. | All |
| `stream idle timeout` | The API stopped streaming partway through the answer — send your message again to carry on. | Claude |
| `internal_server_error` / `internal server error` | Internal server error — usually temporary. Try again shortly. | All |
| `bad gateway` | Bad gateway error (502) — usually temporary. Try again shortly. | All |
| `service unavailable` | API temporarily unavailable (503). Try again in a few minutes. | All |
| `gateway timeout` | API gateway timed out (504) — usually temporary. Try again shortly. | All |
| `403 forbidden` / `forbidden: forbidden` (OpenCode) | The model's provider refused the request (403 Forbidden). Check that your account or API key there can use this model, or pick another with /model ([#1783](https://github.com/littlebearapps/untether/issues/1783)). | All |

## Rate limits

| Pattern | Hint | Engines |
|---------|------|---------|
| `rate limit` | Rate limited — wait a minute, then send your message again. | All |
| `too many requests` | Rate limited — wait a minute, then send your message again. | All |

## Model errors

Every Antigravity model or effort rejection starts with `invalid model selection`, so the effort patterns are checked before it.

| Pattern | Hint | Engines |
|---------|------|---------|
| `requires --effort` | That model needs an effort level — agy offers low, medium, high. Set one with `/reasoning set <level>` or in /config → Effort, then send your message again. The levels are the ones agy's refusal names, shown only when they are all levels Untether knows ([#1046](https://github.com/littlebearapps/untether/issues/1046)). | Antigravity |
| `" effort (available:` / `invalid --effort` / `conflicts with --effort` | That effort level isn't available for this Antigravity model — pick another in /config → Effort, or use a model id without an effort suffix. | Antigravity |
| `invalid model selection` | Antigravity doesn't recognise that model. Run `agy models` on the host for the list, or `/model clear`. | Antigravity |
| `not found. use --list-models` | Pi doesn't recognise that model. Run `pi --list-models` on the host for the list, or `/model clear`. | Pi |
| `not supported when using codex with a chatgpt account` | That model isn't available on a ChatGPT sign-in. Pick another with /model, or `/model clear` (then `/new` if the session stays on the old model). | Codex |
| `model_not_found` | Model not available. Check the model name in `/config`. | All |
| `invalid_model` | Model not available. Check the model name in `/config`. | All |
| `model not available` | Model not available. Check the model name in `/config`. | All |
| `does not exist` | The requested resource was not found. Check your model or configuration. | All |

A model id or session id that could be read as a command-line flag is refused before the engine starts, on every engine ([#1034](https://github.com/littlebearapps/untether/issues/1034)): `🛑 That model id isn't valid, so nothing was started.` means the chat's, cron's or config's model id starts with a dash or contains spaces or control characters — fix it with `/model set <id>` or `/model clear`. `🛑 That session id isn't valid, so nothing was started. This chat's saved session isn't affected.` means the resume line you sent or replied to doesn't hold a real session id for that engine — a Pi resume also has to be a Pi session id or a file in Pi's sessions folder, and a Codex resume a thread id ([#1064](https://github.com/littlebearapps/untether/issues/1064), [#1065](https://github.com/littlebearapps/untether/issues/1065)). The chat's own session is kept: send your message without the resume line to carry on, or `/new` for a fresh one ([#1069](https://github.com/littlebearapps/untether/issues/1069)). Antigravity has its own wording for both (see [Antigravity messages](#antigravity-messages)).

## Context length

| Pattern | Hint | Engines |
|---------|------|---------|
| `argument list too long` | The message is too long to start this engine. Split it up, or put the text in a project file and ask the engine to read it ([#1781](https://github.com/littlebearapps/untether/issues/1781)). | AMP, Gemini (Pi and OpenCode take prompts of any size since v0.36.3) |
| `context_length_exceeded` | Session context is too long. Start a fresh session with `/new`. | Claude, Codex, OpenCode |
| `max_tokens` | Token limit exceeded. Start a fresh session with `/new`. | Claude, Codex, OpenCode |
| `context window` | Session context is too long. Start a fresh session with `/new`. | Claude, Codex, OpenCode |
| `too many tokens` | Token limit exceeded. Start a fresh session with `/new`. | All |
| `maximum context length` | Session context is too long. Start a fresh session with `/new` ([#1718](https://github.com/littlebearapps/untether/issues/1718)). | All |

## Content safety

| Pattern | Hint | Engines |
|---------|------|---------|
| `content_filter` / `content filter` | Request blocked by content safety filter. Try rephrasing your prompt. | All |
| `harm_category` | Request blocked by content safety filter. Try rephrasing your prompt. | Gemini |
| `prompt_blocked` | Request blocked by content safety filter. Try rephrasing your prompt. | Gemini |
| `safety_block` | Request blocked by content safety filter. Try rephrasing your prompt. | Gemini |

## Reasoning level

These are checked before the generic `invalid_request_error` pattern, because the same 400 carries that type too. The hints are engine-neutral: `reasoning.effort` is an OpenAI Responses-API parameter, so an OpenCode run on an OpenAI provider can hit it as well.

| Pattern | Hint | Engines |
|---------|------|---------|
| `cannot be used with reasoning.effort` | The model's reasoning level can't be combined with a tool that is switched on (usually web search). Raise the reasoning level: in /config → Reasoning if this engine offers it there, otherwise in the engine's own config file (for Codex, model_reasoning_effort in ~/.codex/config.toml). | Codex, OpenCode (OpenAI) |
| `reasoning.effort` | The model doesn't accept this reasoning level. Choose another one: in /config → Reasoning if this engine offers it there, otherwise in the engine's own config file (for Codex, model_reasoning_effort in ~/.codex/config.toml). | Codex, OpenCode (OpenAI) |

## Invalid request

| Pattern | Hint | Engines |
|---------|------|---------|
| `invalid_request_error` | The API rejected the request (invalid_request_error) — the error below says why. Check the model and reasoning settings in /config; if they look right, update the engine CLI. | Claude, Codex |

## Session errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `session not found` | The saved session wasn't found — it may have been deleted or expired. Send `/new` to start a fresh session. When the same card says the saved session was already cleared, the hint says to just send your message again instead. | All |

## Network and connection errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `connection refused` / `connect econnrefused` / `econnrefused: unable to connect` | The engine couldn't reach a service it needs (connection refused). Check that the service (a local model server or proxy, for example) is running on the host, then send your message again. | All |
| `fetch failed` / `connection error.:` (Pi) / `cannot connect to api:` (OpenCode) | The engine couldn't reach its model provider. Check the host's network and the provider's address, then send your message again ([#1783](https://github.com/littlebearapps/untether/issues/1783)). | Pi, OpenCode |
| `connecttimeout` | Connection timed out. Check your network, then try again. | All |
| `readtimeout` | Connection timed out — usually transient. Try again. | All |
| `name or service not known` | DNS resolution failed — check your network connection. | All |
| `network is unreachable` | Network is unreachable — check your internet connection. | All |
| `certificate verify failed` | SSL certificate verification failed. Check network, proxy, or certificates. | All |
| `ssl handshake` | SSL/TLS handshake failed. Check network, proxy, or certificates. | All |

## CLI and filesystem errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `command not found` | Engine CLI not found. Check that it is installed and in your PATH. | All |
| `enoent` | Engine CLI not found. Check that it is installed and in your PATH. | All |
| `no space left` | Disk full — free up space and try again. | All |
| `permission denied` | Permission denied — check file and directory permissions. | All |
| `read-only file system` | File system is read-only — check mount and permissions. | All |

## Signal errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `sigterm` | Untether was restarted. Your session is saved — resume by sending a new message. | All |
| `sigkill` | The process was forcefully terminated (timeout or out of memory). Resume by sending a new message. | All |
| `sigabrt` | The process aborted unexpectedly. Try starting a fresh session with `/new`. | All |

## Process and execution errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `error_during_execution` | The session could not be loaded. Send `/new` to start a fresh session. When the same card says the saved session was already cleared, the hint says to just send your message again instead ([#1168](https://github.com/littlebearapps/untether/issues/1168)). Shown only when the run had no turns; a run that did work before failing gets no hint, and a session Untether closed at its time limit says so instead ([#887](https://github.com/littlebearapps/untether/issues/887)). When the failed session was named by a resume line and isn't the chat's saved one, the hint says the saved session isn't affected instead, on every engine, and the card carries no resume line for the failed session ([#1070](https://github.com/littlebearapps/untether/issues/1070)). | Claude |
| `finished without a result event` | The engine exited before producing a final answer. Try sending a new message to resume. | All |
| `finished but no session_id` | The engine crashed during startup. Check that the CLI is installed and working. | All |
| `error_max_turns` | Claude Code stopped at its turn limit before finishing (a trigger's `max_turns` in `untether.toml`). Your session is saved — send a message to carry on, or raise `max_turns` for the trigger. Also matched on the result's subtype when the text doesn't name it. | Claude |
| `error_max_budget_usd` | Claude Code stopped at its spending cap before finishing (a trigger's `max_budget_usd` in `untether.toml`). Your session is saved — send a message to carry on, or raise `max_budget_usd` for the trigger. Also matched on the result's subtype. | Claude |

## Engine-specific errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `require paid credits` | AMP execute mode requires paid credits. Add credits at ampcode.com/pay. | AMP (deprecated) |
| `amp login` | Run `amp login` to authenticate with Sourcegraph. | AMP (deprecated) |
| `antigravity ended with status canceled` | Antigravity cancelled the turn itself (long turns sometimes end this way). Send your message again, or split the task into smaller steps. | Antigravity |
| `antigravity ended with status` | Antigravity ended the turn without finishing it. Send your message again; /new if it keeps happening. | Antigravity |
| `retryable=true` / `retryable=false` | agy's own flag on a model error: a temporary error (wait, then send again), or one retrying won't fix (rephrase, /model, or /new). | Antigravity |
| `codex turn interrupted` / `codex turn failed` | Codex ended the turn without its own message: send your message again (and /new if a failure repeats). | Codex (app-server) |
| `codex app-server sent an unreadable` | Untether couldn't read a reply from Codex; the CLI may be newer than this Untether. Update Untether. | Codex (app-server) |
| `pi run error` / `pi run aborted` | Pi ended the run without its own message: send your message again (check Pi's provider settings if an error repeats). | Pi |
| `session found in different project` | That session belongs to another project: send `/<that project>` and the resume line in one message, or send your message without the resume line ([#1813](https://github.com/littlebearapps/untether/issues/1813)). | Pi |
| `but produced no events` / `without an agent_end event` | Pi exited before doing anything (often MCP servers still starting), or its output stopped early: send your message again. | Pi |
| `failed (rc=` | Any other non-zero CLI exit (checked last, so a stderr line or a signal exit wins): send your message again; /new or /export and report it if it keeps failing. Dropped, like the fallback, when the card says the saved session was cleared. | All |
| OpenCode `Unexpected server error` with a `/model` override set | OpenCode reports a model it doesn't know only this way. Before any output, the card adds that the model may be the cause: check the id with `opencode models` on the host, or `/model clear` for the default. | OpenCode |
| `🛑 Codex's … mode needs the app-server transport` | Refused before spawn: Ask me, Ask before writes, Auto-review and Plan first work only with `transport = "app-server"` under `[engines.codex]`. Set it, or pick Full auto or Safe in /config → Approval policy. The chat's session is kept. | Codex (exec) |
| `gemini result status:` | Gemini returned an unexpected result. Try a fresh session with `/new`. | Gemini (deprecated) |

## Antigravity messages

Antigravity CLI (`agy`) errors are Untether's own messages, written when the runner recognises what went wrong. Where a hint above applies, it is shown with them. The agy output that triggers each one is listed in the [Antigravity runner reference](runners/antigravity/runner.md#errors).

| Message starts | Meaning | What to do |
|---|---|---|
| `Antigravity CLI isn't signed in on this host` | agy wanted a browser sign-in | Sign in with `agy` in a terminal on the host, or use the API-key or Enterprise route |
| `Google is asking this account to verify itself or appeal a Terms of Service block` | Google has blocked or challenged the account | Run `agy` in a terminal on the host to see Google's link. Untether won't retry |
| `This Antigravity quota is used up` | A quota group is exhausted | `/usage` shows when each group resets |
| `Antigravity's AI credits balance is too low to continue` | Out of AI credits | Top up, or wait for the quota reset |
| `That Antigravity conversation no longer exists` | agy doesn't know the resume id | Send the message again; a new conversation starts |
| `Antigravity was interrupted` | The run was cancelled or the process was signalled | Reply to the resume line to continue |
| `🛑 That model id isn't valid for Antigravity, so nothing was started.` | The chat's, cron's or config's model id has a space, a leading dash or another character Antigravity model ids don't use | `/model set <id>` with a valid id (`agy models` lists them), or `/model clear` |
| `🛑 That Antigravity conversation id isn't valid, so nothing was started.` | The resume line or saved session holds something that isn't a conversation id | `/new`, then send the message again |
| `⏳ Another run is still active in this project.` (on Claude and Antigravity `⏳ A Claude run…` / `⏳ An Antigravity run is still active…`) | `/continue` would have opened the session that run is working on, in this chat or another, so nothing was sent ([#1931](https://github.com/littlebearapps/untether/issues/1931)). After an ordinary message: a `/continue` in this project hasn't said for 30 seconds which session it opened, and it may be this one | Wait for the run, or `/cancel` it, then send yours again |
| `The conversation Antigravity had recorded for this project no longer exists, so nothing was resumed.` | `/continue` found this project's last conversation in agy's record, but agy no longer has it. The chat's saved session is untouched | Send a normal message to carry on from the chat's own conversation or start a new one, or reply to a resume line |
| `No Antigravity conversation for this project yet` | `/continue` found no conversation run from this project's own directory. Conversations in a parent or child folder don't count | Send a normal message to start one, or reply to a resume line |
| `Antigravity's most recent conversation in this folder has also been run from another folder` | `/continue` can't tell which project that conversation belongs to, so it wasn't resumed | Send a normal message, or reply to the resume line of the conversation you want |
| `That conversation belongs to /<project>, and Antigravity can't move it to another folder` | The resume line is for a conversation that started in another project or branch; agy would keep working there | Do what the message says, or send your message without the resume line ([#1864](https://github.com/littlebearapps/untether/issues/1864)) |
| `Untether couldn't read where this conversation was started` | `antigravity_folders.json` beside `untether.toml` can't be read just now, so Untether can't rule out that Antigravity would work in another project | Send the message again. If it keeps happening, check the file's permissions |
| `This project's folder has changed since the conversation started` | The project's `path`, or the folder its branch is checked out in, is not the one the conversation works in | `/new`, then send the message again |
| `Untether couldn't read Antigravity's record of recent conversations` | agy's last-conversations file is unreadable or not in the expected form, so `/continue` resumed nothing | Send a normal message, or reply to a resume line. `antigravity.continue.refused` in the logs gives the reason |
| `Antigravity needs a project` | The chat, cron or webhook has no project directory, or its path can't be resolved | In a chat: `/ctx set <project>`, or add a `[projects.*]` entry. For a cron or webhook: add `project = "…"` to it (the chat's own project isn't used) |
| `🛑 Antigravity CLI <version> is older than 1.3.1` | agy is too old | `agy update` on the host |
| `⚠️ Antigravity was blocked from using a …` | agy refused a tool in Workspace: usually a file outside the project, or one agy protects inside it (such as `.env`, `.git` or `.vscode`); a shell command only in a conversation that isn't on Untether's no-shell agent | `/config` → Permission mode → Full access, then `/new` (agy keeps a conversation on the tools it started with). See [Troubleshooting](../how-to/troubleshooting.md#antigravity-cli) |
| `Ask me needs Telegram approvals, which aren't set up on this host` | Untether's agy plugin isn't installed | Run `untether agy-gate install` on the host, or pick Workspace or Full access in `/config` |
| `Ask me needs Telegram approvals, and they aren't ready for this project` | The plugin is disabled, edited or outdated, or agy doesn't list it for the project (the message gives the reason) | Run `untether agy-gate status --project <folder>` on the host and repair what it says |
| `Ask me isn't available in this project` | The project contains Untether's own code, or agy hooks, plugins, agents or MCP servers Untether doesn't manage (named in the message) | Use Workspace or Full access there, or remove that config |
| `Telegram approvals aren't running for this agy run` / `… stopped responding during this agy run` | An Ask me run whose hooks didn't reach Untether was stopped | `untether agy-gate status --project <folder>` on the host; reinstall the plugin if it was changed |
| `⚠️ This plan card has expired` / `ℹ️ A newer plan replaced this one` | An Antigravity Plan first card was tapped after a restart, after 24 hours, or after a newer plan | Send a message to plan again, then use the new card |
| `⚠️ This chat's project directory changed since the plan was written` | The project or branch path moved between the plan and the Approve tap | Send a message to plan again |
| `agy's own settings change its permission checks` | agy's `toolPermission` setting would approve tools by itself | Set it back to `request-review`, or pick Full access |
| `Untether couldn't confirm agy's tool-permission setting` | Neither the check before the run nor agy's first event gave agy's `toolPermission`, so a Workspace run was stopped | Try again in a few minutes. If it keeps happening, check `agy -p /config` works on the host and update Untether; or pick Full access |
| `Untether couldn't read agy's tool-permission setting before this run` | A scheduled Workspace run was held because the `agy -p /config` check failed or returned no `toolPermission` | Nothing to change: the next fire checks again. If it persists, run `agy -p /config` on the host |
| `agy's workspace config changed since someone last ran Antigravity` | A scheduled run was held because the project's agy hooks, plugins or MCP config changed | Check the listed files on the host if you didn't change them. The next message sent in the chat runs with the changed config and shows a ⚠️ row; the schedule then runs again. An `/at` or `/loop` run doesn't release it |
| `Untether's agy plugin (untether-gate) isn't what Untether installed (…), so this scheduled run is held` | Untether's own agy plugin was edited, replaced or is from another version; its hooks run in every agy session on the host | Check what changed in `~/.gemini/config/plugins/untether-gate/`, then run the command the message names (`untether agy-gate install --force`). A message in the chat doesn't release this hold |
| `Untether couldn't check agy's hooks, plugins and MCP servers` | Scheduled runs are held because the check couldn't finish | Trim the project's `.agents/` folder so the check can finish. A message sent in the chat still runs and shows why in a ⚠️ row, but doesn't release the hold |
| `agy reported a model/agent error` | agy exited with a turn-level failure | Retry; check `/usage` |
| `antigravity ended with status <status>` | agy finished with a status other than success or error | Retry, or split the task |
| `antigravity failed (<exit>)` | agy exited without a result | Read the excerpt underneath; URLs, tokens and paths in it are redacted |
| `Compaction isn't available` | This agy version has no headless `/compact` (agy 1.5.25 and later, 1.6.4 included; it worked up to 1.5.18), so nothing was started and the conversation is kept | Usually nothing: agy still compacts long conversations on its own. To compact now, run `agy --conversation <id>` on the host with the id from the chat's resume line, type `/compact`, quit, and carry on in Telegram; or send `/new` for a fresh conversation ([details](../how-to/antigravity.md#compact-the-conversation)) |

## Account errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `account_suspended` | Your account has been suspended. Check your provider's dashboard. | All |
| `account_disabled` | Your account has been disabled. Check your provider's dashboard. | All |

## Proxy and timeout errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `407 proxy` | Proxy authentication required. Check your proxy configuration. | All |
| `deadline exceeded` | Request timed out — usually transient. Try again. | All |
| `timeout exceeded` | Request timed out — usually transient. Try again. | All |

## Exit code errors

| Pattern | Hint | Engines |
|---------|------|---------|
| `rc=137` / `rc=-9` | Forcefully terminated (out of memory). Resume by sending a new message. | All |
| `rc=143` / `rc=-15` | Terminated by signal (SIGTERM). Resume by sending a new message. | All |
