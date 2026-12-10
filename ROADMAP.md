# Roadmap

This roadmap reflects the project's direction based on recent development and community feedback. It is not a commitment — priorities may shift as the ecosystem evolves. Website: [untether.cc](https://untether.cc).

## Latest release — v0.36.2

Most installs need no config change, but read [Upgrading to v0.36.2](https://littlebearapps.com/help/untether/update/#upgrading-to-v0362) first.

- **Codex app-server mode** — set `transport = "app-server"` under `[codex]` and Codex gets approval cards with diff previews, Plan first with an Approve Plan card, question buttons, `/steer`, live sessions, `/compact`, context % and sub-agent rows. The `exec` mode stays the default, and Codex runs read-only in projects Codex doesn't trust
- **Safer webhooks and crons** — webhooks can set their own permission mode, model, reasoning and allowed tools; `webhook_defaults = "strict"` gives them safe defaults (and becomes the default in v0.37.0); secrets can come from an environment variable or a file; each scheduled run is logged to a run journal and can set its own environment and run limits
- **Tighter environments** — Codex and OpenCode now see only allowlisted environment variables, as Claude, Pi and Antigravity already did, and `untether.toml` is written so only its owner can read it
- **Claude asks when it should** — Claude Code's own "ask first" requests now reach you as buttons in every mode, and each approval prompt says why Claude is asking
- **Antigravity live sessions and trusted config** — an opt-in warm `agy` process between messages, and Ask me can run beside your own agy hooks or MCP servers once a chat admin trusts them
- **Pi and OpenCode reasoning** — `/reasoning` now sets Pi's thinking level and OpenCode's variant

## Next — v0.36.3

- **OpenCode through the Agent Client Protocol (ACP)** — approval buttons with diffs, cancel, context %, compaction and sub-agent rows, question buttons, the plan agent, and live sessions with steer. We'll also decide whether ACP lets Untether support OpenCode 2.x, and look at ACP for Antigravity CLI
- **Smarter triggers** — overlap and de-duplication rules, project-level run defaults, posting to a forum topic, turning a single trigger on or off, webhook body filters, Grafana-compatible signatures with replay protection, and catching up on missed crons
- **Nothing lost across a restart** — queued follow-ups, messages sent while Untether was down and scheduled runs fired during a restart are kept or clearly reported
- **Who can approve** — an allowlist of people who can answer approval buttons, including for scheduled runs

## Near-term

- **Reliability and polish (v0.36.4)** — smaller fixes across the engines, Telegram menus, scheduling and restarts
- **Security hardening and maintenance** — ongoing fixes shipped alongside each release

## Mid-term

- **Additional transport backends** — Discord and Slack transports via the plugin system
- **Improved onboarding diagnostics** — expand `untether doctor` with network, permission and engine health checks
- **Web dashboard** — browser-based UI for monitoring active runs and session history
- **Multi-user support** — per-user permissions and session isolation in group chats (v0.36.0 added the first piece: `approval_originator_only`, so only the person who started a run can answer its approvals)
- **Agent orchestration** — chain multiple engines in a single workflow (e.g., Claude for planning, Codex for execution)
- **Cost tracking enhancements** — per-project budgets, weekly summaries (historical reporting shipped via `/stats` in v0.30.0; Stop at limit in v0.36.0)

## Shipped

- **Codex app-server mode** — approvals, plan mode, steer and live sessions for Codex (v0.36.2)
- **Antigravity CLI engine** — Google's successor to Gemini CLI as its own engine, with Workspace, Plan first, Ask me and Full access modes (v0.36.1)
- **Live sessions, steer and Loop mode** — Claude sessions that stay open for background work, steered follow-ups, and Untether-run `/loop` schedules (v0.36.0)
- **Gemini CLI and Amp engines** — added in v0.32.0; ⚠️ **deprecated in v0.36.0** and no longer supported
- **Webhook-driven workflows** — trigger agent runs from CI/CD events, GitHub webhooks or external services (the triggers system, with cron and webhook support)
- **Session statistics** — `/stats` for per-engine run counts, actions and duration (v0.30.0)
- **Device re-authentication** — `/auth` for headless Codex re-auth via Telegram (v0.30.0)

## Future

- **Retire the Gemini CLI and Amp engines** — no removal is scheduled; both stay included (deprecated) until a future release drops them, along with the Amp-only `/threads` command
- **Self-hosted relay mode** — run the Telegram bridge on a remote server with secure tunnelling to local agents
- **Additional transports** — Matrix, WhatsApp or other messaging platforms via the plugin system

Pi RPC mode and a Pi extension bridge are no longer planned; Pi keeps its current JSON-mode runner.

## Contributing

Have a feature idea? Share it in [Discussions → Ideas](https://github.com/littlebearapps/untether/discussions/categories/ideas) — ideas that gather support become tracked issues. Found a bug? [Open an issue](https://github.com/littlebearapps/untether/issues/new/choose).
