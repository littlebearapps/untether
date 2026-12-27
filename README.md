<p align="center">
  <img src="https://raw.githubusercontent.com/littlebearapps/untether/master/docs/assets/untether-logo-full.svg" height="200" alt="Untether" />
</p>

<p align="center">
  <strong>Telegram bridge for AI coding agents.</strong><br>
  Send tasks by voice or text, stream progress live, and approve changes — from your phone, anywhere.
</p>

<p align="center">
  🌐 <a href="https://untether.cc"><strong>untether.cc</strong></a> · 📖 <a href="#-documentation">Help guides</a>
</p>

<p align="center">
  <a href="https://github.com/littlebearapps/untether/actions/workflows/ci.yml"><img src="https://github.com/littlebearapps/untether/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://pypi.org/project/untether/"><img src="https://img.shields.io/pypi/v/untether" alt="PyPI" /></a>
  <a href="https://pypi.org/project/untether/"><img src="https://img.shields.io/pypi/dm/untether" alt="PyPI Downloads" /></a>
  <a href="https://pypi.org/project/untether/"><img src="https://img.shields.io/pypi/pyversions/untether" alt="Python" /></a>
  <a href="https://github.com/littlebearapps/untether/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License" /></a>
</p>

<p align="center">
  <a href="#-quick-start">Quick start</a> · <a href="#-what-you-get">Features</a> · <a href="#-supported-engines">Engines</a> · <a href="#-documentation">Docs</a> · <a href="#-contributing">Contributing</a>
</p>

---

Your AI coding agents need a terminal, but you don't need to sit at one. Untether runs on your machine (or server) and connects [Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Codex](https://github.com/openai/codex), [OpenCode](https://opencode.ai), [Pi](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) and [Antigravity CLI](https://antigravity.google) to a Telegram bot. Send a task from your phone, watch the agent work in real time, tap a button when it needs permission, and read the result when it's done — no desk, no SSH, no screen sharing. The agent keeps running if you close Telegram or lose signal.

<p align="center">
  <img src="https://raw.githubusercontent.com/littlebearapps/untether/master/docs/assets/screenshots/hero-collage.jpg" alt="Send tasks by voice, approve plans remotely, and get reports back from background agents and CI" width="100%" />
</p>
<p align="center"><sub>* Feature availability varies by engine — see <a href="#engine-compatibility">engine compatibility</a></sub></p>

---

## ⚡ Quick start

You need **Python 3.12+**, [uv](https://docs.astral.sh/uv/) (or pipx), and at least one agent CLI on your `PATH` (`claude`, `codex`, `opencode`, `pi` or `agy`).

```sh
uv tool install untether        # recommended
# or
pipx install untether

untether                        # first run starts the setup wizard
```

The wizard creates your Telegram bot (or takes an existing token), picks a [workflow mode](https://littlebearapps.com/help/untether/choose-a-mode/) — assistant, workspace or handoff — and connects your chat. Then message your bot:

> fix the failing tests in src/auth

Step-by-step: [Install and onboard](https://littlebearapps.com/help/untether/install/) → [First run](https://littlebearapps.com/help/untether/first-run/). Update with `uv tool upgrade untether` (or `pipx upgrade untether`), then send `/restart` from Telegram. Before upgrading, read the [upgrade notes](https://littlebearapps.com/help/untether/update/) for each version you're skipping (v0.36.0 has breaking changes).

---

## 🎯 What you get

- 📡 **Live progress** — tool calls, file changes and elapsed time stream into one message as the agent works ([verbose progress](https://littlebearapps.com/help/untether/verbose-progress/))
- 🔐 **Approvals from your phone (Claude, Codex app-server, Antigravity)** — approve tool calls, plans and questions with inline buttons and a diff or command preview, and pick a permission mode per chat with `/planmode` or `/config` ([interactive approval](https://littlebearapps.com/help/untether/interactive-approval/), [plan mode](https://littlebearapps.com/help/untether/plan-mode/))
- ↪️ **Live sessions and steering (Claude, Codex app-server, Antigravity)** — the session stays open between messages, background tasks stay visible, and `/steer` sends a follow-up into the running turn (Antigravity needs Untether's agy plugin to steer, and its live sessions are opt-in) ([steer follow-ups](https://littlebearapps.com/help/untether/steer-follow-ups/))
- 🧩 **Codex app-server mode** — set `transport = "app-server"` under `[codex]` to run Codex over its own app-server protocol: approval cards, Plan first, question buttons, `/steer`, live sessions, `/compact` and context % in the status line. The default `exec` mode stays non-interactive ([Codex approval policy](https://littlebearapps.com/help/untether/interactive-approval/#codex-cli--approval-policy), [configuration](https://littlebearapps.com/help/untether/config/))
- 🎙️ **Voice** — send Telegram's own dictation as text, with no extra service or API key, or send voice notes, transcribed by any Whisper-compatible endpoint you set up ([voice notes](https://littlebearapps.com/help/untether/voice-notes/))
- 📁 **Projects, branches and worktrees** — `/myproject @feat/thing` targets a repo and branch, with parallel runs in isolated worktrees ([projects](https://littlebearapps.com/help/untether/projects/), [worktrees](https://littlebearapps.com/help/untether/worktrees/))
- 💬 **Three workflow modes** — ongoing chat, forum topics per project, or reply-to-continue handoff ([choose a mode](https://littlebearapps.com/help/untether/choose-a-mode/))
- 💰 **Cost and usage tracking** — per-run and daily budgets, outlier alerts, optional stop-at-limit, `/usage` breakdowns ([cost budgets](https://littlebearapps.com/help/untether/cost-budgets/))
- ⏰ **Schedules and webhooks** — cron and webhook triggers that can set their own permission mode, model and run limits, one-shot `/at 30m …` runs and Claude Loop mode ([schedule tasks](https://littlebearapps.com/help/untether/schedule-tasks/), [webhooks and cron](https://littlebearapps.com/help/untether/webhooks-and-cron/))
- 🔄 **Terminal ↔ Telegram resume** — start in your terminal, pick it up with `/continue` ([cross-environment resume](https://littlebearapps.com/help/untether/cross-environment-resume/))
- ⚙️ **Settings and files from chat** — `/config` button menu, `/browse`, `/file put`/`get` and agent-delivered files ([inline settings](https://littlebearapps.com/help/untether/inline-settings/), [file transfer](https://littlebearapps.com/help/untether/file-transfer/))

Every command is listed in the [commands reference](https://littlebearapps.com/help/untether/commands-and-directives/).

---

## 🔌 Supported engines

| Engine | Install | Good at |
|--------|---------|---------|
| [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | `npm i -g @anthropic-ai/claude-code` | Complex refactors, architecture, long context — and the fullest set of interactive features |
| [Codex](https://github.com/openai/codex) | `npm i -g @openai/codex` | Fast edits, shell commands, quick fixes; approval cards, plan mode and live sessions on the opt-in app-server transport³ |
| [OpenCode](https://opencode.ai) | `npm i -g opencode-ai@1` | 75+ providers via Models.dev, local models (**1.x only** — 2.x is refused before it starts) |
| [Pi](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) | `npm i -g @earendil-works/pi-coding-agent` | Multi-provider auth, conversational |
| [Antigravity CLI](https://antigravity.google)⁴ | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` | Google's Gemini models, per-model effort, quota groups and credits in `/usage` (agy 1.3.1+) |

Use your existing Claude or ChatGPT subscription — no extra API keys needed unless you want API billing (for Antigravity CLI in a shared bot, use a Gemini API key; see the note below). Switch engines per message (`/codex …`) or per chat (`/agent set claude`) — see [switch engines](https://littlebearapps.com/help/untether/switch-engines/).

### Engine compatibility

| Feature | Claude Code | Codex | OpenCode | Pi | Antigravity⁴ |
|---------|:-----------:|:-----:|:--------:|:--:|:-:|
| Progress streaming, resume, voice input, model override | ✅ | ✅ | ✅ | ✅ | ✅ |
| Terminal resume (`/continue`) | ✅ | ✅ | ✅ | ✅² | ✅ |
| Reasoning / effort levels⁵ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Cost tracking | ✅ | ~¹ | ✅ | ~¹ | ~¹ |
| Subscription usage (`/usage`) | ✅ | ✅ | — | — | ~⁶ |
| Pre-run approval policy (`/config`) | ✅ | ✅ | — | — | ✅⁴ |
| Interactive approvals, plan mode, questions, diff preview | ✅ | ✅³ | — | — | ✅⁴ |
| Live sessions, `/steer` | ✅ | ✅³ | — | — | ~⁷ |
| Context % in status line | ✅ | ✅³ | — | — | ~⁶ |
| Context compaction shown | ✅ | ✅³ | — | ✅ | ~⁸ |
| Device re-auth (`/auth codex`) | — | ✅ | — | — | — |

¹ Token counts only, no USD cost. ² Pi needs `provider = "openai-codex"` for OAuth subscriptions in headless mode. ³ **Codex app-server transport only**, opt-in per install with `[codex] transport = "app-server"`; the default exec transport runs Codex non-interactively (Full auto or Safe). Codex asks questions only in plan mode, and runs read-only in projects it doesn't list as trusted. Guide: [Use Codex](https://littlebearapps.com/help/untether/codex/). ⁴ Antigravity runs with a pre-run permission mode: **Workspace** (default — reads and edits files in the project; no shell, web or MCP tools; not a sandbox), **Plan first** (a plan card with Approve / Deny / Let's discuss), **Ask me** (Approve / Deny cards; needs Untether's agy plugin, `untether agy-gate install`) or **Full access**. The plugin also brings question buttons and `/steer`. **After switching a chat between Workspace or Plan first and Ask me or Full access, send `/new`.** Guide: [Use Antigravity CLI](https://littlebearapps.com/help/untether/antigravity/). ⁵ The levels offered depend on the engine and model; Pi uses its `--thinking` levels and OpenCode its provider's variant names. ⁶ `/usage` shows agy's quota groups and AI credits. Context % is an estimate (`~N% ctx`), shown only when the chat has a model set. ⁷ Live sessions are opt-in (`[antigravity] live_sessions = true`, Workspace and Full access chats only); `/steer` needs the agy plugin. ⁸ `/compact` runs agy's own compaction where agy offers it headless; agy's automatic compactions are counted in the status line but get no row of their own. OpenCode and Pi run non-interactively; see the [full compatibility table](https://github.com/littlebearapps/untether/blob/master/docs/reference/runners/index.md#engine-compatibility).

> ℹ️ **Antigravity and Google's terms.** Google's revised [Antigravity terms](https://antigravity.google/terms) (§6, December 2026) permit running the unmodified `agy` CLI headless or wrapped by another tool, which is how Untether runs it; Untether never reads your Google credentials. The terms still forbid sharing one person's entitlement across multiple users, so **don't let several people drive one Google sign-in** (for example in a group chat) — use a Gemini API key or an Enterprise sign-in for a shared bot. See [switch engines](https://littlebearapps.com/help/untether/switch-engines/#antigravity-cli).

### Deprecated engines

[Gemini CLI](https://github.com/google-gemini/gemini-cli) and [Amp](https://ampcode.com) still ship and load, but are **deprecated and no longer supported** — no testing, no bug fixes, and they may be removed in a future release. Google retired Gemini CLI for individual accounts on 18 June 2026; its successor, Antigravity CLI, is supported as its own `antigravity` engine (above). Amp remotely refuses clients it considers out of date, so a working setup can stop without notice. Details: [troubleshooting](https://littlebearapps.com/help/untether/troubleshooting/#why-does-my-gemini-run-stall-or-my-amp-run-fail-immediately).

---

## 🔒 Privacy and security

Untether runs entirely on your machine: no telemetry, no analytics, no phone-home, no auto-updates. Its own outbound calls are the Telegram Bot API, Anthropic's subscription-usage endpoint for Claude (using Claude Code's existing login, only for `/usage` and the opt-in usage footer) and, only if you enable it, a voice-transcription endpoint; agent CLIs call their own vendors' APIs. If you talk to your agent, a voice note's recording goes to the transcription endpoint you set. Telegram says its dictation turns speech into text on your device, so sent as text it leaves no recording to transcribe. Config lives in `~/.untether/untether.toml` — it holds your bot token, so never commit it. Lock the bot to your Telegram user ID (in a shared bot, optionally name who may restart it or answer approvals with `admin_user_ids` and `approver_user_ids`) and read [security hardening](https://littlebearapps.com/help/untether/security/) and [where your data goes](https://littlebearapps.com/help/untether/faq/#where-does-my-code-and-data-go). Upgrading? v0.36.3 is a security release: see its [upgrade notes](https://littlebearapps.com/help/untether/update/#upgrading-to-v0363) (hosts using Antigravity's Ask me must re-run `untether agy-gate install`) and [SECURITY.md](https://github.com/littlebearapps/untether/blob/master/SECURITY.md#security-improvements-in-v0363).

---

## 📖 Documentation

Full docs live in the [help centre](https://littlebearapps.com/help/untether/) (mirrored from [`docs/`](https://github.com/littlebearapps/untether/tree/master/docs)).

- **Tutorials** — [install](https://littlebearapps.com/help/untether/install/), [first run](https://littlebearapps.com/help/untether/first-run/), [conversation modes](https://littlebearapps.com/help/untether/conversation-modes/), [projects and branches](https://littlebearapps.com/help/untether/projects-and-branches/), [multi-engine workflows](https://littlebearapps.com/help/untether/multi-engine/)
- **How-to guides** — [all guides](https://github.com/littlebearapps/untether/tree/master/docs/how-to), including [switch engines](https://littlebearapps.com/help/untether/switch-engines/), [use Antigravity CLI](https://littlebearapps.com/help/untether/antigravity/), [group chats](https://littlebearapps.com/help/untether/group-chat/), [forum topics](https://littlebearapps.com/help/untether/topics/), [model and reasoning](https://littlebearapps.com/help/untether/model-reasoning/), [session export](https://littlebearapps.com/help/untether/export-sessions/) and [uninstall](https://littlebearapps.com/help/untether/uninstall/)
- **Reference** — [configuration](https://littlebearapps.com/help/untether/config/), [commands](https://littlebearapps.com/help/untether/commands-and-directives/), [engine runners](https://github.com/littlebearapps/untether/tree/master/docs/reference/runners), [architecture](https://littlebearapps.com/help/untether/architecture/)
- **Help** — [FAQ](https://littlebearapps.com/help/untether/faq/), [troubleshooting](https://littlebearapps.com/help/untether/troubleshooting/), [changelog](https://littlebearapps.com/help/untether/changelog/) and [upgrade notes](https://littlebearapps.com/help/untether/update/)

---

## 🤝 Contributing

Found a bug? [Open an issue](https://github.com/littlebearapps/untether/issues/new/choose). Questions and ideas go to [GitHub Discussions](https://github.com/littlebearapps/untether/discussions) ([Q&A](https://github.com/littlebearapps/untether/discussions/categories/q-a), [Ideas](https://github.com/littlebearapps/untether/discussions/categories/ideas)); follow [Announcements](https://github.com/littlebearapps/untether/discussions/categories/announcements) for a plain-English summary of every release.

Want to contribute code? See [CONTRIBUTING.md](https://github.com/littlebearapps/untether/blob/master/CONTRIBUTING.md). To report a vulnerability privately, see [SECURITY.md](https://github.com/littlebearapps/untether/blob/master/SECURITY.md).

---

## 🙏 Acknowledgements

Untether is a fork of [takopi](https://github.com/banteg/takopi) by [@banteg](https://github.com/banteg), which provided the original Telegram-to-Codex bridge. Untether extends it with interactive permission control, multi-engine support, plan mode, cost tracking and much more.

## 📄 Licence

[MIT](https://github.com/littlebearapps/untether/blob/master/LICENSE) — made by [Little Bear Apps](https://github.com/littlebearapps) 🐶
