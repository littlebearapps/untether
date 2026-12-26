"""Actionable hints for common engine error messages."""

from __future__ import annotations

import socket

# (pattern_substring, hint_text) — first match wins.
# Order: end-of-life/unsupported-client → CLI argv/config drift (#830) → the
# generic "no longer supported" fallback → auth → subscription/billing
# → overload/server → rate limits → model → context → content safety
# → setting compatibility (#416) → invalid request → session → network
# → signals → execution.
# #228: a resume that fails before its first turn. Named so the bridge can
# withhold it from a run that did have turns (#887) — the patterns below only
# see the error text.
SESSION_NOT_LOADED_HINT = (
    "The session could not be loaded \N{EM DASH} Claude Code may have"
    " archived or expired it. Send /new to start a fresh session."
)
# #1196: OpenCode's NotFoundError for a resumed session. The bridge swaps it
# for a "just send again" wording when it has already cleared the session.
SESSION_NOT_FOUND_HINT = (
    "The saved session wasn't found \N{EM DASH} it may have been deleted or"
    " expired. Send /new to start a fresh session."
)
# #1813: Pi 1.10's own words for a session of another folder. Named so the
# bridge can prefer it to its "archived or expired" stale resume line hint.
SESSION_OTHER_PROJECT_HINT = (
    "That session belongs to another project. To carry it on, send"
    " /<that project> and the resume line in one message. To stay in this"
    " chat's project, send your message without the resume line."
)
# #1196: the next step on an error card when no hint matches the error text,
# so every error card says what to do.
FALLBACK_HINT = (
    "Send your message again. If it keeps failing, /new starts a fresh"
    " session \N{EM DASH} or /export this chat and report it."
)
# #1439: any other non-zero CLI exit ("codex failed (rc=1)."). Named so the
# bridge drops it, like the fallback, when it has just cleared the session.
CLI_EXIT_HINT = (
    "The engine CLI exited with an error before finishing; its last output"
    " is below. Send your message again \N{EM DASH} if it keeps failing,"
    " /new starts a fresh session, or /export this chat and report it."
)

_HINT_PATTERNS: list[tuple[str, str]] = [
    # --- Engine end-of-life / unsupported client ---
    # These MUST stay first. Both signatures are emitted by CLIs that exit
    # rc=0, so without a hint the run surfaces as an empty answer rather than a
    # failure. They also outrank the generic "invalid_request_error" pattern
    # below, which AMP's 426 payload would otherwise match with a vaguer hint.
    (
        "ineligibletiererror",
        "Gemini CLI is end-of-life for individual and free Google accounts"
        " (18 June 2026). The `gemini` engine is deprecated in Untether"
        " \N{EM DASH} switch engines via /config, or migrate to Antigravity CLI"
        " (antigravity.google).",
    ),
    (
        "gemini code assist for individuals",
        "Gemini CLI is end-of-life for individual and free Google accounts"
        " (18 June 2026). The `gemini` engine is deprecated in Untether"
        " \N{EM DASH} switch engines via /config, or migrate to Antigravity CLI"
        " (antigravity.google).",
    ),
    (
        "this version of amp is no longer supported",
        "AMP is refusing this client version. Run `amp update` to upgrade."
        " The `amp` engine is deprecated in Untether and may stop working again"
        " without notice.",
    ),
    # --- CLI argv / config drift (#830) ---
    # Codex's config loader rejects a retired key with this wording (e.g.
    # `approval_policy = "untrusted"` from 0.149.0). It must outrank the
    # generic "no longer supported" end-of-life fallback below, which would
    # otherwise blame the client version.
    (
        "is no longer supported; remove this setting",
        "A setting in your Codex config (`~/.codex/config.toml`, a `--profile`"
        " file, or `[engines.codex] extra_args`) is no longer supported by the"
        " installed Codex CLI \N{EM DASH} remove the key the error names.",
    ),
    # clap argv rejections. Kept to clap's exact shapes (a quote before `for`,
    # a dash after the quote) so agent/API prose doesn't match.
    (
        "' for '--",
        "The engine CLI rejected a command-line flag \N{EM DASH} this Untether"
        " version may not match the installed CLI. Update Untether, and report"
        " it if the problem persists.",
    ),
    (
        "a value is required for '--",
        "The engine CLI rejected a command-line flag \N{EM DASH} this Untether"
        " version may not match the installed CLI. Update Untether, and report"
        " it if the problem persists.",
    ),
    (
        "error: unexpected argument '-",
        "The engine CLI rejected a command-line flag \N{EM DASH} this Untether"
        " version may not match the installed CLI. Update Untether, and report"
        " it if the problem persists.",
    ),
    # Antigravity CLI (agy, Go flag package): an unknown flag exits rc 2.
    (
        "flags provided but not defined",
        "The engine CLI rejected a command-line flag \N{EM DASH} this Untether"
        " version may not match the installed CLI. Update Untether, and report"
        " it if the problem persists.",
    ),
    (
        "no longer supported",
        "The engine CLI reports that this client version or account tier is no"
        " longer supported by its provider. Update the CLI, or switch engines"
        " via /config.",
    ),
    # --- Authentication ---
    (
        "isn't signed in on this host",
        "Run `agy` once in a terminal on the host to sign in, then send your"
        " message again. On a server, the Gemini API key route"
        ' (`modelProvider: "gemini"` +'
        " `GEMINI_API_KEY`) or Enterprise ADC (`AGY_ADC_AUTH=true`) avoids"
        " interactive sign-in.",
    ),
    (
        "access token could not be refreshed",
        "Run `codex login --device-auth` to re-authenticate.",
    ),
    (
        "log out and sign in again",
        "Run `codex login` to re-authenticate.",
    ),
    # #1687: Pi 1.10 with no key or sign-in for the chosen model's provider
    # ("No API key found for mistral."). Pi's own advice, /login, is a Pi TUI
    # command, so the hint says where to run it.
    (
        "no api key found for",
        "Pi has no API key or sign-in for that model's provider on this host."
        " Sign in there (run `pi`, then `/login`), or set the provider's key"
        " variable (such as `MISTRAL_API_KEY`) for the Untether service"
        " \N{EM DASH} or use `/model clear` to go back to Pi's default model.",
    ),
    (
        "anthropic_api_key",
        "Check that ANTHROPIC_API_KEY is set in your environment.",
    ),
    (
        "openai_api_key",
        "Check that OPENAI_API_KEY is set in your environment.",
    ),
    (
        "google_api_key",
        "Check that your Google API key is set in your environment.",
    ),
    (
        "authentication_error",
        "API key is invalid or expired."
        " Check your API key configuration and try again.",
    ),
    (
        "invalid_api_key",
        "API key is invalid or expired."
        " Check your API key configuration and try again.",
    ),
    # #1718: OpenAI-style 401 text without the ``invalid_api_key`` code.
    (
        "incorrect api key provided",
        "API key is invalid or expired."
        " Check your API key configuration and try again.",
    ),
    (
        "api_key_invalid",
        "API key is invalid or expired."
        " Check your API key configuration and try again.",
    ),
    (
        "invalid x-api-key",
        "API key is invalid or expired."
        " Check your API key configuration and try again.",
    ),
    # --- Subscription / billing limits ---
    # #1439 (fleet sample): Claude Code's model caps and credit refusals name
    # the remedy themselves ("Switch to another model …"); without a hint
    # the card added "send your message again", which fails the same way.
    (
        "switch to another model",
        "Claude Code can't use this model right now (its usage limit or"
        " credits). Pick another model with /model, or wait for the reset,"
        " then send your message again.",
    ),
    (
        "switch models with /model",
        "Claude Code can't use this model right now (its usage limit or"
        " credits). Pick another model with /model, or wait for the reset,"
        " then send your message again.",
    ),
    (
        "out of extra usage",
        "Subscription usage limit reached. Your session is saved"
        " \N{EM DASH} wait for the reset window shown above, then resume.",
    ),
    (
        "hit your limit",
        "Subscription usage limit reached. Your session is saved"
        " \N{EM DASH} wait for the reset window shown above, then resume.",
    ),
    # #1439 (fleet sample): "You've hit your weekly limit · resets …",
    # "… session limit · resets …" — the shapes "hit your limit" misses.
    (
        "limit \N{MIDDLE DOT} resets",
        "Subscription usage limit reached. Your session is saved"
        " \N{EM DASH} wait for the reset window shown above, then resume.",
    ),
    (
        "insufficient_quota",
        "OpenAI billing quota exceeded. Check your billing dashboard"
        " at platform.openai.com and add credits, then resume.",
    ),
    (
        "exceeded your current quota",
        "OpenAI billing quota exceeded. Check your billing dashboard"
        " at platform.openai.com and add credits, then resume.",
    ),
    (
        "billing_hard_limit_reached",
        "OpenAI billing hard limit reached. Increase your spend limit"
        " at platform.openai.com, then resume.",
    ),
    (
        "resource_exhausted",
        "Google API quota exhausted. Check your quota at"
        " console.cloud.google.com, then resume.",
    ),
    (
        "insufficient balance",
        "Your account with the model's provider is out of credit. Add credit"
        " there, or pick another model with /model, then send your message"
        " again.",
    ),
    (
        "credit balance is too low",
        "Your account with the model's provider is out of credit. Add credit"
        " there, or pick another model with /model, then send your message"
        " again.",
    ),
    # Antigravity's own quota / credits errors (#558).
    (
        "quota is used up",
        "/usage shows each quota group and when it resets.",
    ),
    (
        # #1752: agy's own wording, when it comes as a result error.
        "individual quota reached",
        "/usage shows each quota group and when it resets.",
    ),
    (
        "third-party quota reached",
        "/usage shows each quota group and when it resets.",
    ),
    (
        "ai credits balance is too low",
        "/usage shows each quota group and when it resets.",
    ),
    # #1783: Pi's and OpenCode's plan limits ("The usage limit has been
    # reached", "You have hit your ChatGPT usage limit (pro plan)", "5 hour
    # usage limit reached"). After the engine-specific limits above, before
    # the "wait a minute" rate limits below: both arrive as a 429.
    (
        "usage limit",
        "The usage limit on this account is reached. Wait for it to reset, or"
        " switch model with /model or engine with /config, then send your"
        " message again.",
    ),
    # --- API overload / server errors ---
    (
        "overloaded_error",
        "Anthropic API is overloaded. This is temporary"
        " \N{EM DASH} your session is saved. Try again in a few minutes.",
    ),
    # #1439 (fleet sample): Claude Code's short form.
    (
        "api error: overloaded",
        "The API server is overloaded. This is temporary"
        " \N{EM DASH} your session is saved. Try again in a few minutes.",
    ),
    (
        "stream idle timeout",
        "The API stopped streaming partway through the answer (usually"
        " temporary). Your session is saved \N{EM DASH} send your message"
        " again to carry on.",
    ),
    (
        "is overloaded",
        "The API server is overloaded. This is temporary"
        " \N{EM DASH} your session is saved. Try again in a few minutes.",
    ),
    # #1783: Pi shows a provider's error body (``529: {"message":"Overloaded"``).
    (
        '"overloaded"',
        "The API server is overloaded. This is temporary"
        " \N{EM DASH} your session is saved. Try again in a few minutes.",
    ),
    (
        "internal_server_error",
        "The API returned an internal server error. This is usually temporary"
        " \N{EM DASH} your session is saved. Try again shortly.",
    ),
    (
        "internal server error",
        "The API returned an internal server error. This is usually temporary"
        " \N{EM DASH} your session is saved. Try again shortly.",
    ),
    (
        "bad gateway",
        "The API returned a bad gateway error (502). This is usually temporary"
        " \N{EM DASH} your session is saved. Try again shortly.",
    ),
    (
        "service unavailable",
        "The API is temporarily unavailable (503). Your session is saved"
        " \N{EM DASH} try again in a few minutes.",
    ),
    (
        "gateway timeout",
        "The API gateway timed out (504). This is usually temporary"
        " \N{EM DASH} your session is saved. Try again shortly.",
    ),
    (
        "403 forbidden",
        "The model's provider refused the request (403 Forbidden). Check that"
        " your account or API key there can use this model, or pick another"
        " with /model.",
    ),
    # OpenCode's words for a plain 403.
    (
        "forbidden: forbidden",
        "The model's provider refused the request (403 Forbidden). Check that"
        " your account or API key there can use this model, or pick another"
        " with /model.",
    ),
    # --- Rate limits ---
    (
        "rate limit",
        "Rate limited \N{EM DASH} wait a minute, then send your message again.",
    ),
    (
        "too many requests",
        "Rate limited \N{EM DASH} wait a minute, then send your message again.",
    ),
    # --- Model errors ---
    # Antigravity (#558): every agy model/effort rejection starts "invalid
    # model selection", so the effort shapes must outrank it.
    (
        '" effort (available:',
        "That effort level isn't available for this Antigravity model \N{EM DASH}"
        " pick another in /config \N{RIGHTWARDS ARROW} Effort, or use a model id"
        " without an effort suffix.",
    ),
    (
        "invalid --effort",
        "That effort level isn't available for this Antigravity model \N{EM DASH}"
        " pick another in /config \N{RIGHTWARDS ARROW} Effort, or use a model id"
        " without an effort suffix.",
    ),
    (
        "conflicts with --effort",
        "That effort level isn't available for this Antigravity model \N{EM DASH}"
        " pick another in /config \N{RIGHTWARDS ARROW} Effort, or use a model id"
        " without an effort suffix.",
    ),
    (
        "invalid model selection",
        "Antigravity doesn't recognise that model. Run `agy models` on the host"
        " for the list, or `/model clear`.",
    ),
    # #1518: Pi's unknown model ('Model "x" not found. Use --list-models …').
    (
        "not found. use --list-models",
        "Pi doesn't recognise that model. Run `pi --list-models` on the host"
        " for the list, or `/model clear`.",
    ),
    # #1439 (dev sample): Codex refuses some models on a ChatGPT sign-in.
    (
        "not supported when using codex with a chatgpt account",
        "That model isn't available when Codex signs in with a ChatGPT"
        " account. Pick another with /model, or `/model clear` for Codex's"
        " default (then `/new` if this session stays on the old model).",
    ),
    (
        "model_not_found",
        "Model not available. Check the model name in /config"
        " \N{EM DASH} it may not be available for your account or region.",
    ),
    (
        "invalid_model",
        "Model not available. Check the model name in /config"
        " \N{EM DASH} it may not be available for your account or region.",
    ),
    (
        "model not available",
        "Model not available. Check the model name in /config"
        " \N{EM DASH} it may not be available for your account or region.",
    ),
    (
        "does not exist",
        "The requested resource was not found."
        " Check your model or configuration, then try again.",
    ),
    # --- Context length ---
    # #1781: AMP and Gemini still pass the prompt as an argument.
    (
        "argument list too long",
        "The message is too long to start this engine. Split it up, or put the"
        " text in a project file and ask the engine to read it.",
    ),
    (
        "context_length_exceeded",
        "Session context is too long. Start a fresh session with /new.",
    ),
    (
        "max_tokens",
        "Token limit exceeded. Start a fresh session with /new.",
    ),
    (
        "context window",
        "Session context is too long. Start a fresh session with /new.",
    ),
    (
        "too many tokens",
        "Token limit exceeded. Start a fresh session with /new.",
    ),
    # #1718: the plain-text form of ``context_length_exceeded``.
    (
        "maximum context length",
        "Session context is too long. Start a fresh session with /new.",
    ),
    # --- Content safety ---
    (
        "content_filter",
        "Request blocked by content safety filter. Try rephrasing your prompt.",
    ),
    (
        "content filter",
        "Request blocked by content safety filter. Try rephrasing your prompt.",
    ),
    (
        "harm_category",
        "Request blocked by content safety filter. Try rephrasing your prompt.",
    ),
    (
        "prompt_blocked",
        "Request blocked by content safety filter. Try rephrasing your prompt.",
    ),
    (
        "safety_block",
        "Request blocked by content safety filter. Try rephrasing your prompt.",
    ),
    # --- Reasoning level / tool compatibility (#416) ---
    # These MUST stay ahead of the generic "invalid_request_error" below: both
    # 400 bodies carry that type, and the generic hint would send users to
    # update a CLI that isn't outdated. The hints are engine-neutral on
    # purpose: get_error_hint() only sees the message, `reasoning.effort` is an
    # OpenAI Responses-API parameter (an OpenCode run on an OpenAI provider can
    # hit it too, with no /config Reasoning page), and the level may come from
    # the engine's own config file rather than an Untether override. Verbatim
    # codex-cli 0.157.1 bodies: tests/fixtures/codex_turn_failed_minimal_reasoning.jsonl.
    (
        "cannot be used with reasoning.effort",
        "The model's reasoning level can't be combined with a tool that is"
        " switched on (usually web search). Raise the reasoning level: in"
        " /config \N{RIGHTWARDS ARROW} Reasoning if this engine offers it there,"
        " otherwise in the engine's own config file (for Codex,"
        " model_reasoning_effort in ~/.codex/config.toml).",
    ),
    (
        "reasoning.effort",
        "The model doesn't accept this reasoning level. Choose another one: in"
        " /config \N{RIGHTWARDS ARROW} Reasoning if this engine offers it there,"
        " otherwise in the engine's own config file (for Codex,"
        " model_reasoning_effort in ~/.codex/config.toml).",
    ),
    # --- Invalid request ---
    (
        "invalid_request_error",
        "The API rejected the request (invalid_request_error) \N{EM DASH} the"
        " error below says why. Check the model and reasoning settings in"
        " /config; if they look right, update the engine CLI.",
    ),
    # --- Session errors ---
    (
        "session not found",
        SESSION_NOT_FOUND_HINT,
    ),
    # --- Network / connection errors ---
    (
        "connection refused",
        "The engine couldn't reach a service it needs (connection refused)."
        " Check that the service (a local model server or proxy, for example)"
        " is running on the host, then send your message again.",
    ),
    # #1783: the wording Node (Pi) and OpenCode give the same thing.
    (
        "connect econnrefused",
        "The engine couldn't reach a service it needs (connection refused)."
        " Check that the service (a local model server or proxy, for example)"
        " is running on the host, then send your message again.",
    ),
    (
        "econnrefused: unable to connect",
        "The engine couldn't reach a service it needs (connection refused)."
        " Check that the service (a local model server or proxy, for example)"
        " is running on the host, then send your message again.",
    ),
    (
        "connection error.: ",
        "The engine couldn't reach its model provider. Check the host's network"
        " and the provider's address, then send your message again.",
    ),
    (
        "cannot connect to api: ",
        "The engine couldn't reach its model provider. Check the host's network"
        " and the provider's address, then send your message again.",
    ),
    (
        "fetch failed",
        "The engine couldn't reach its model provider (fetch failed). Check"
        " the host's network and the provider's address, then send your"
        " message again.",
    ),
    (
        "connecttimeout",
        "Connection timed out before reaching the API."
        " Check your network, then try again.",
    ),
    (
        "readtimeout",
        "Connection timed out \N{EM DASH} this is usually transient. Try again.",
    ),
    (
        "name or service not known",
        "DNS resolution failed \N{EM DASH} check your network connection.",
    ),
    (
        "network is unreachable",
        "Network is unreachable \N{EM DASH} check your internet connection.",
    ),
    (
        "certificate verify failed",
        "SSL certificate verification failed."
        " Check your network, proxy, or certificate configuration.",
    ),
    (
        "ssl handshake",
        "SSL/TLS handshake failed."
        " Check your network, proxy, or certificate configuration.",
    ),
    # --- CLI / filesystem errors ---
    (
        "command not found",
        "Engine CLI not found. Check that it is installed and in your PATH.",
    ),
    (
        "enoent",
        "Engine CLI not found. Check that it is installed and in your PATH.",
    ),
    (
        "no space left",
        "Disk full \N{EM DASH} free up space and try again.",
    ),
    (
        "permission denied",
        "Permission denied \N{EM DASH} check file and directory permissions.",
    ),
    (
        "read-only file system",
        "File system is read-only \N{EM DASH} check mount and permissions.",
    ),
    # --- Signal errors ---
    (
        "sigterm",
        "Untether was restarted. Your session is saved"
        " \N{EM DASH} resume by sending a new message.",
    ),
    (
        "sigkill",
        "The process was forcefully terminated (timeout or out of memory)."
        " Your session is saved \N{EM DASH} try resuming by sending a new message.",
    ),
    (
        "sigabrt",
        "The process aborted unexpectedly. Try starting a fresh session with /new.",
    ),
    # --- Execution errors ---
    ("error_during_execution", SESSION_NOT_LOADED_HINT),
    # --- Process / session errors ---
    (
        "finished without a result event",
        "The engine exited before producing a final answer."
        " This can happen after a crash or timeout."
        " Your session is saved \N{EM DASH} try sending a new message to resume.",
    ),
    (
        "finished but no session_id",
        "The engine exited before establishing a session."
        " This usually means it crashed during startup."
        " Check that the engine CLI is installed and working, then try again.",
    ),
    # --- Claude result limits (a trigger's max_turns / max_budget_usd) ---
    (
        "error_max_turns",
        "Claude Code stopped at its turn limit before finishing (a trigger's"
        " max_turns in untether.toml). Your session is saved \N{EM DASH} send"
        " a message to carry on, or raise max_turns for the trigger.",
    ),
    (
        "error_max_budget_usd",
        "Claude Code stopped at its spending cap before finishing (a trigger's"
        " max_budget_usd in untether.toml). Your session is saved \N{EM DASH}"
        " send a message to carry on, or raise max_budget_usd for the trigger.",
    ),
    # --- Engine-specific errors ---
    (
        "require paid credits",
        "AMP execute mode requires paid credits."
        " Add credits at ampcode.com/pay, then try again.",
    ),
    (
        "amp login",
        "Run `amp login` to authenticate with Sourcegraph.",
    ),
    (
        "antigravity ended with status canceled",
        "Antigravity cancelled the turn itself (long turns sometimes end this"
        " way). Send your message again, or split the task into smaller steps.",
    ),
    # #1439: INVALID / WAITING / RUNNING / a status newer than Untether.
    (
        "antigravity ended with status",
        "Antigravity ended the turn without finishing it. Send your message"
        " again \N{EM DASH} if it keeps happening, /new starts a fresh"
        " conversation.",
    ),
    # #1439: agy's own ``retryable`` flag on a model / agent error.
    (
        "retryable=true",
        "Antigravity's model hit a temporary error. Wait a moment, then send"
        " your message again.",
    ),
    (
        "retryable=false",
        "Antigravity's model couldn't handle this request, and agy says"
        " retrying won't help. Rephrase it, pick another model with /model,"
        " or start a fresh conversation with /new.",
    ),
    # #1439: Codex app-server turns that end without Codex's own message.
    (
        "codex turn interrupted",
        "Codex stopped the turn before it finished. Your session is saved"
        " \N{EM DASH} send your message again to carry on.",
    ),
    (
        "codex turn failed",
        "Codex ended the turn with an error but didn't say why. Send your"
        " message again \N{EM DASH} if it keeps failing, /new starts a fresh"
        " session.",
    ),
    (
        "codex app-server sent an unreadable",
        "Untether couldn't read a reply from Codex \N{EM DASH} the installed"
        " Codex CLI may be newer than this Untether. Update Untether, and"
        " report it if it keeps happening.",
    ),
    # #1439: Pi runs that end without Pi's own error message.
    (
        "pi run error",
        "Pi ended the run with an error but didn't say why. Send your message"
        " again \N{EM DASH} if it keeps failing, check Pi's provider settings"
        " on the host, or /new for a fresh session.",
    ),
    (
        "pi run aborted",
        "Pi aborted the run. Your session is saved \N{EM DASH} send your"
        " message again to carry on.",
    ),
    ("session found in different project", SESSION_OTHER_PROJECT_HINT),
    (
        "but produced no events",
        "Pi exited before doing anything \N{EM DASH} often its MCP servers were"
        " still starting. Send your message again.",
    ),
    (
        "without an agent_end event",
        "Pi's output stopped before the run finished. Your session is saved"
        " \N{EM DASH} send your message again to carry on.",
    ),
    (
        "gemini result status:",
        "Gemini returned an unexpected result. Try a fresh session with /new.",
    ),
    # --- Account errors ---
    (
        "account_suspended",
        "Your account has been suspended. Check your provider's dashboard for details.",
    ),
    (
        "account_disabled",
        "Your account has been disabled. Check your provider's dashboard for details.",
    ),
    # --- Proxy / timeout errors ---
    (
        "407 proxy",
        "Proxy authentication required. Check your proxy configuration.",
    ),
    (
        "deadline exceeded",
        "Request timed out \N{EM DASH} this is usually transient. Try again.",
    ),
    (
        "timeout exceeded",
        "Request timed out \N{EM DASH} this is usually transient. Try again.",
    ),
    # --- Generic exit code errors (signal deaths not caught above) ---
    (
        "rc=137",
        "The process was forcefully terminated (out of memory)."
        " Your session is saved \N{EM DASH} try resuming by sending a new message.",
    ),
    (
        "rc=143",
        "The process was terminated by a signal (SIGTERM)."
        " Your session is saved \N{EM DASH} try resuming by sending a new message.",
    ),
    (
        "rc=-9",
        "The process was forcefully terminated (out of memory)."
        " Your session is saved \N{EM DASH} try resuming by sending a new message.",
    ),
    (
        "rc=-15",
        "The process was terminated by a signal (SIGTERM)."
        " Your session is saved \N{EM DASH} try resuming by sending a new message.",
    ),
    # #1439: any other non-zero exit ("codex failed (rc=1)."), last so a
    # recognised line in the stderr excerpt or a signal exit wins.
    ("failed (rc=", CLI_EXIT_HINT),
]


# #1046: agy refuses a model that has no default effort level when no
# ``--effort`` is passed, and names the levels it takes:
# ``--model gemini-3.8-flash requires --effort (available: low, medium, high)``.
# The id is valid, so this must outrank "invalid model selection" (the same
# refusal's prefix). The levels come from agy's text: named only when every
# one is a level Untether knows, otherwise the hint drops the list.
_NEEDS_EFFORT_PATTERN = "requires --effort"


def _needs_effort_hint(error_message: str) -> str:
    from .utils.antigravity_quota import EFFORT_VOCABULARY, efforts_from_refusal

    levels = efforts_from_refusal(error_message)
    offers = ""
    if levels and all(level in EFFORT_VOCABULARY for level in levels):
        offers = f" \N{EM DASH} agy offers {', '.join(levels)}"
    return (
        f"That model needs an effort level{offers}. Set one with"
        " `/reasoning set <level>` or in /config \N{RIGHTWARDS ARROW} Effort,"
        " then send your message again."
    )


# Codex app-server's typed ``TurnError.codexErrorInfo`` (#962), which the
# runner passes as ``usage["codex_error_info"]``. Checked before the text
# patterns: the type is exact, Codex's wording isn't stable.
CODEX_ERROR_INFO_HINTS: dict[str, str] = {
    "usageLimitExceeded": "Codex usage limit reached. Your session is saved"
    " \N{EM DASH} wait for the limit to reset, then resume.",
    # #1752 (0.179.0): an admin's limit, so there may be no reset to wait for.
    "gatewaySpendLimitExceeded": "Your organisation's spend limit for Codex has"
    " been reached. Your session is saved \N{EM DASH} ask your admin to raise the"
    " limit, then resume.",
    "rateLimitExceeded": "Codex is rate limiting requests. Your session is saved"
    " \N{EM DASH} try again in a minute.",
    "serverOverloaded": "The Codex service is overloaded. This is temporary"
    " \N{EM DASH} your session is saved. Try again in a few minutes.",
    "policyCapacityUnavailable": "Codex has no capacity for this request right"
    " now. Your session is saved \N{EM DASH} try again in a few minutes.",
    "contextWindowExceeded": "Session context is too long. Start a fresh"
    " session with /new.",
    "modelNotFound": "Codex doesn't recognise that model. Check the name with"
    " /model, or `/model clear` to use Codex's default (then `/new` if this"
    " session stays on the old model).",
    "unauthorized": "Run `codex login` to re-authenticate.",
    "cyberPolicy": "Codex declined this request under OpenAI's cybersecurity"
    " policy. Try rephrasing it.",
    # 0.171.0 (F3).
    "bioPolicy": "Codex declined this request under OpenAI's biosecurity"
    " policy. Try rephrasing it.",
    # #963: Auto-review's circuit breaker (with auto_review.circuit_break_action
    # = "strict" in Codex's config).
    "tooManyDenials": "Codex's auto-review denied too many actions and stopped"
    " the turn. Switch to Ask me in /config → Approval policy to decide"
    " yourself.",
    "inferenceHookDenied": "Your Codex workspace's inference hook denied this"
    " request. Check the hook in your Codex config.",
}


def codex_error_info_hint(code: object, resets_at: object = None) -> str | None:
    """The hint for a Codex ``codexErrorInfo`` name, or None. A cap hit
    names when the limit resets (*resets_at*, epoch seconds, #966)."""
    hint = CODEX_ERROR_INFO_HINTS.get(code) if isinstance(code, str) else None
    if hint and code == "usageLimitExceeded" and isinstance(resets_at, int):
        from .runners.codex_reads import time_until

        hint += f" It resets in {time_until(resets_at)}."
    return hint


# #1380: Claude Code's logged-out result, ``Not logged in · Please run /login``
# (CLI 2.1.330). The user is on Telegram, so the hint names the host. A token
# refresh by another Claude process on the host can cause it briefly.
_CLAUDE_LOGGED_OUT_PATTERN = "please run /login"


def _claude_logged_out_hint() -> str:
    host = socket.gethostname() or "the host"
    return (
        f"Claude Code on `{host}` isn't logged in. If this happened mid-session,"
        " send your message again \N{EM DASH} another Claude process on the"
        " host may have been refreshing its login. If it keeps happening, run"
        f" `claude auth login` (or `claude`, then `/login`) on `{host}`."
    )


def get_error_hint(error_message: str) -> str | None:
    """Return an actionable hint for a known error pattern, or None."""
    lower = error_message.lower()
    if _NEEDS_EFFORT_PATTERN in lower:
        return _needs_effort_hint(error_message)
    if _CLAUDE_LOGGED_OUT_PATTERN in lower:
        return _claude_logged_out_hint()
    for pattern, hint in _HINT_PATTERNS:
        if pattern in lower:
            return hint
    return None
