# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| Latest release on PyPI | Yes |
| Older releases | No |

Only the latest published release receives security fixes. Please upgrade before reporting. Since v0.36.0, the 0.36.x line is the supported one and 0.35.x no longer receives fixes.

## Reporting a vulnerability

**Do not open a public issue.** Instead, use one of these channels:

- **Email:** [security@littlebearapps.com](mailto:security@littlebearapps.com)
- **GitHub Security Advisories:** [Report a vulnerability](https://github.com/littlebearapps/untether/security/advisories/new)

Include:
- Description of the vulnerability
- Steps to reproduce
- Untether version and Python version
- Any relevant logs (redact credentials)

## Response timeline

| Step | Target |
|------|--------|
| Acknowledgement | Within 48 hours |
| Initial assessment | Within 5 business days |
| Fix for critical issues | Within 7 days |
| Public disclosure | After fix is released |

## Scope

**In scope:**
- Untether application code
- Configuration parsing and validation
- Telegram transport security
- Subprocess management and session handling
- The webhook and cron trigger server, including webhook authentication
- Untether's agy plugin for Antigravity CLI (`untether agy-gate install`), which approves or blocks agy's tool calls in **Ask me**, and the checks Untether runs before an Antigravity run

**Out of scope:**
- Upstream agent CLIs (Claude Code, Codex, OpenCode, Pi, Antigravity CLI) — report to their respective maintainers
- Telegram Bot API — report to [Telegram](https://telegram.org/blog/bug-bounty)
- Bot token management — token security is the operator's responsibility
- Issues requiring physical access to the host machine

## Security improvements in v0.36.3

- **One set of secret patterns for logs and error cards** ([#1599](https://github.com/littlebearapps/untether/issues/1599)). The log and the error-card, `/export` and `untether config` redactors each missed keys the other caught (Anthropic `sk-ant-…` keys in the log, bot tokens and `github_pat_…` on cards). Both now use the same patterns, which also cover Groq, GitLab, Slack, npm and AWS key shapes, OAuth `accessToken` values, `--api-key <value>` flags and any value under a credential-named key. Approval cards stay unredacted, so you see exactly what Approve runs.
- **Host operators and approvers for shared bots** ([#1589](https://github.com/littlebearapps/untether/issues/1589), [#1133](https://github.com/littlebearapps/untether/issues/1133)). Optional `admin_user_ids` limits `/restart`, `/auth codex` and pausing every trigger to the users you list, and `approver_user_ids` limits who can answer approvals and questions, scheduled runs included. Both are empty by default, which changes nothing.
- **`/auth codex` only in a private chat** ([#1582](https://github.com/littlebearapps/untether/issues/1582)). The Codex sign-in code is never posted into a group, and the `codex login` process gets Codex's filtered environment.
- **Replies route only from the bot's own messages** ([#1583](https://github.com/littlebearapps/untether/issues/1583)). A resume or `dir:` line in someone else's message can no longer send your reply to another project, branch or session.
- **Changing a chat's or topic's project needs a group admin** ([#1588](https://github.com/littlebearapps/untether/issues/1588)). `/ctx set`, `/ctx clear` and `/topic` are admin-only in groups, and a project directive from anyone else no longer rebinds the topic.
- **`/cmd@other_bot` reaches only that bot** ([#1590](https://github.com/littlebearapps/untether/issues/1590)). In a group with several Untether bots, a permission-mode change, restart or cancel meant for one bot no longer lands on all of them.
- **Cron and webhook runs can't schedule a loop** ([#1576](https://github.com/littlebearapps/untether/issues/1576)). With Loop mode on, a Claude run started by a cron or webhook used to be able to register a loop through `CronCreate` or `ScheduleWakeup`; its iterations then ran as attended runs in the chat's own permission mode, without the trigger's limits. Untether now refuses to schedule anything from an unattended run and tells the model so.
- **File deny globs ignore case and cover more secret files** ([#1592](https://github.com/littlebearapps/untether/issues/1592)). `.ENV`, `ID_RSA` or `a/.SSH/config` are now refused like their lower-case names (on macOS they open the same files), and the defaults add `.dev.vars`, `.aws/credentials`, `credentials.json`, `.git-credentials`, `.pgpass`, `id_ecdsa`, `id_dsa`, `*.p12` and `*.pfx`, and Antigravity's Ask me gate asks before editing any of them ([#1663](https://github.com/littlebearapps/untether/issues/1663)). Agent config files (`.claude/**`, `.mcp.json`, `CLAUDE.md`…) are a recommended addition you opt in to: see [Security → Agent configuration files](docs/how-to/security.md#agent-configuration-files-recommended-addition).
- **State files are private** ([#1595](https://github.com/littlebearapps/untether/issues/1595)). The JSON state beside `untether.toml` (undelivered final answers, `/loop` prompts, session ids) is written `0600` in a `0700` folder whatever the service umask, and the config-permissions notice flags a readable state folder or file even when the config holds no secret.
- **Tracebacks no longer print local variables** ([#1579](https://github.com/littlebearapps/untether/issues/1579)). The console log's error tracebacks used to show each frame's locals, so a failed `/usage` call could write the Claude Code OAuth token to the log. Tracebacks are now plain, redacted like every other log field, and indented so they can't imitate a log line.

## Security improvements in v0.36.2

v0.36.2 tightens scheduled runs, secrets and engine environments, and adds Codex approvals on the app-server transport. Upgrade notes: [Upgrading to v0.36.2](docs/how-to/update.md#upgrading-to-v0362).

- **Claude's own "ask first" requests ask you** ([#882](https://github.com/littlebearapps/untether/issues/882)). In plan, auto and bypass-permissions chats, a `permissions.ask` rule, a hook that asks, a risky `rm` or an auto-mode escalation now shows Approve / Deny instead of being approved. Requests Claude Code marks as needing you at the session are denied in every mode. Approval prompts also show why Claude is asking ([#939](https://github.com/littlebearapps/untether/issues/939)).
- **Strict webhook defaults** ([#1118](https://github.com/littlebearapps/untether/issues/1118), [#1122](https://github.com/littlebearapps/untether/issues/1122)). Webhooks can set their own `permission_mode`, `model`, `reasoning` and `allowed_tools`. `[triggers] webhook_defaults = "strict"` skips a webhook with no project or a secret under 32 characters, and needs `allow_unsafe_permission_mode = true` for a mode that skips approvals. The default `compat` warns about each unsafe webhook; `strict` becomes the default in v0.37.0.
- **Secrets out of `untether.toml`, and the file kept private** ([#1219](https://github.com/littlebearapps/untether/issues/1219), [#1268](https://github.com/littlebearapps/untether/issues/1268)). Webhook secrets can come from `secret_env` or `secret_file`. Untether writes `untether.toml` and its backups owner-only and warns once when they're readable by others. `UNTETHER__*` overrides, the bot token included, no longer reach engines, and `untether config list/get` mask secrets unless you pass `--show-secrets`, including header values, URL passwords and query values, and bearer tokens inside list items ([#1600](https://github.com/littlebearapps/untether/issues/1600)).
- **Codex and OpenCode get a filtered environment** ([#1241](https://github.com/littlebearapps/untether/issues/1241), [#1354](https://github.com/littlebearapps/untether/issues/1354)). Like Claude, Pi and Antigravity, they now see only allowlisted variables; so do the deprecated Gemini CLI and AMP engines. Add anything else they need to `[security] env_extra_allow`.
- **Codex trust is never granted by Untether** ([#1040](https://github.com/littlebearapps/untether/issues/1040), [#1240](https://github.com/littlebearapps/untether/issues/1240)). `--trust` is refused in `extra_args`, as are `--remote`, `--remote-auth-token-env`, `--cloud` and `--env`, which move the turn outside Untether's approval policy ([#1394](https://github.com/littlebearapps/untether/issues/1394), [#1514](https://github.com/littlebearapps/untether/issues/1514)). On the app-server transport, a project Codex doesn't trust (including a nested repo, worktree or submodule) runs read-only with a ⚠️ row saying why.
- **A misconfigured engine is disabled, not run on defaults** ([#1283](https://github.com/littlebearapps/untether/issues/1283)). An invalid engine section used to drop restrictive settings such as a read-only `extra_args`.
- **Antigravity trusted config fails closed** ([#1032](https://github.com/littlebearapps/untether/issues/1032)). Ask me can run beside your own agy hooks, plugins or MCP servers only after a chat admin trusts that exact config. Any change asks again, every file edit in such a run asks for approval, and a damaged trust record trusts nothing.
- **Approval replies can be audited** ([#1462](https://github.com/littlebearapps/untether/issues/1462)). Every reply from an allowed user writes one `approval.ingress` line to the service log, written only by the Telegram polling loop, so a tool can check that an approval really came through Telegram.

See the [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md) (v0.36.2 section) for the full entry list.

## Security improvements in v0.36.1

v0.36.1 adds the Antigravity CLI engine with safe defaults and tightens group chats, triggers and error output. Upgrade notes: [Upgrading to v0.36.1](docs/how-to/update.md#upgrading-to-v0361).

- **Antigravity runs are safe by default** ([#558](https://github.com/littlebearapps/untether/issues/558), [#980](https://github.com/littlebearapps/untether/issues/980)). A chat runs in **Workspace** (agy's accept-edits mode, no shell, web or MCP tools; not a sandbox) unless you pick otherwise, and cron and webhook runs never inherit Full access or Ask me from the chat. **Ask me** passes agy's `--dangerously-skip-permissions` only after checking, before every run, that Untether's agy plugin is installed, unedited and loaded for the project, and refuses the run otherwise. Model ids and conversation ids are validated and always joined to their flag, prompts go to agy on stdin, and sign-in URLs, tokens and paths in agy's output are redacted. Read the [Google terms note](docs/how-to/switch-engines.md#antigravity-cli) before using a Google account sign-in.
- **Untrusted agy config is flagged** ([#1043](https://github.com/littlebearapps/untether/issues/1043), [#1044](https://github.com/littlebearapps/untether/issues/1044)). Untether warns when a project carries agy hooks, plugins, agents or MCP servers it doesn't manage, holds scheduled runs after that config changes until someone sends a message in the chat, and holds a scheduled Workspace run when agy's tool-permission setting can't be confirmed. This is a tripwire, not isolation.
- **Changing settings in a group needs a group admin** ([#1042](https://github.com/littlebearapps/untether/issues/1042)). The `/config` menu, `/planmode` and `/verbose` now refuse a change from anyone who isn't a group admin or the creator, as the other settings commands already did.
- **Webhook runs never inherit Claude's `bypassPermissions`** ([#1142](https://github.com/littlebearapps/untether/issues/1142)), and **`[triggers.server] exposed = true`** marks a webhook server behind a tunnel or reverse proxy as public, so `auth = "none"` webhooks are refused there ([#1119](https://github.com/littlebearapps/untether/issues/1119)). Trigger file paths use the full default deny list and failed webhook auth is rate-limited per sender ([#906](https://github.com/littlebearapps/untether/issues/906)); one bad trigger no longer switches off the rest, and webhook secrets stay out of logs ([#1117](https://github.com/littlebearapps/untether/issues/1117)).
- **A model id or resume line can't add a command-line flag** ([#1034](https://github.com/littlebearapps/untether/issues/1034)). Values that start with a dash or contain control characters are refused before any engine starts; Pi resume lines can't write a session file outside Pi's sessions folder ([#1064](https://github.com/littlebearapps/untether/issues/1064)).
- **Secrets in URLs stay out of Telegram** ([#1151](https://github.com/littlebearapps/untether/issues/1151), [#1161](https://github.com/littlebearapps/untether/issues/1161)). Engine error cards and model names shown in footers, `/model`, `/agent` and `/config` mask a URL's login details and query values.
- **Claude's login is read only when you ask for usage** ([#1150](https://github.com/littlebearapps/untether/issues/1150)). A Claude run no longer reads your stored Claude Code login or calls Anthropic's usage endpoint after every answer; only `/usage` and the opt-in subscription-usage footer do.

See the [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md) (v0.36.1 section) for the full entry list.

## Security improvements in v0.36.0

v0.36.0 (published to TestPyPI as release candidates 0.35.5rc1–rc20, then 0.36.0rcN) closes several approval, sandbox and file-access gaps. Upgrade notes:

- **BREAKING — `extra_args` refuses approval and sandbox bypass flags** ([#209](https://github.com/littlebearapps/untether/issues/209)). Claude's `--dangerously-skip-permissions`, `--allowedTools`, `--permission-prompts` and similar, and Codex's `--yolo`, `--dangerously-bypass-approvals-and-sandbox`, `--sandbox danger-full-access`, `-C`/`--cd` and similar, now fail config load: the default engine won't start and any other engine is disabled until the flag is removed. Errors and logs name the flag, never its value. `[engines.claude] dangerously_skip_permissions = true` now logs a warning, since it overrides every `/planmode` choice. See [Security how-to → Engine CLI flags](docs/how-to/security.md#engine-cli-flags-extra_args) for what `extra_args` blocking can't stop.
- **Codex safe mode now restricts Codex** ([#830](https://github.com/littlebearapps/untether/issues/830)). Before v0.36.0, `codex exec` ignored the approval flag Untether passed, so a chat set to **safe** ran exactly like full auto (and on codex-cli 0.149.0+ every safe run failed to start). Safe now uses Codex's read-only sandbox: edits, writes and shell network access are blocked.
- **Claude prompting modes prompt** ([#749](https://github.com/littlebearapps/untether/issues/749)). `default`, `manual` and `acceptEdits` (`/planmode off`) used to approve every tool silently; anything the mode doesn't cover now waits for an Approve / Deny tap. Unattended crons and webhooks in these modes are flagged in the log (`trigger.unattended_approval_risk`), and their requests are denied rather than left waiting (next bullet).
- **BREAKING — unattended trigger runs fail closed** ([#835](https://github.com/littlebearapps/untether/issues/835)). A cron or webhook Claude run never waits on an approval nobody can give, and never approves what an attended run would have asked about: tool approvals, plan approvals and questions are denied at once (`permission.unattended_deny`, listed in the run's final), and in `auto`, `dontAsk` and `bypassPermissions` every request that still reaches Untether is denied. `plan` and prompting-mode crons (including crons with no `permission_mode`, which inherit `plan` by default) now end with a plan or a report instead of acting; give each Claude cron that should act on its own an explicit `permission_mode`. A reply to an unattended run continues in an attended session with normal buttons.
- **Approval buttons are bound to their chat** ([#388](https://github.com/littlebearapps/untether/issues/388)). A forged `claude_control:` callback sent from another chat is refused, so a pending approval can only be answered where it was posted.
- **Opt-in: only the run's originator can answer** ([#388](https://github.com/littlebearapps/untether/issues/388)). In a chat with several allowed users, any of them can answer any approval by default. Set `[transports.telegram] approval_originator_only = true` (hot-reloads) and Claude Code approval buttons, the background-agent approval message and AskUserQuestion answers are accepted only from the person whose message started the run; anyone else gets "Only the person who started this run can answer this." and a WARNING (`callback.not_originator` / `ask_user_question.not_originator`). Cron, webhook, `/at` and loop runs have no originator, so any allowed user can still answer them. See [Group chat → Only the person who started the run can approve](docs/how-to/group-chat.md#only-the-person-who-started-the-run-can-approve-opt-in).
- **OpenCode 2.x is refused before it starts** ([#970](https://github.com/littlebearapps/untether/issues/970)). OpenCode 2.x (`@opencode/cli`) runs prompts on a shared per-user background service, outside Untether's environment allowlist, working directory, cancel and stall watchdog. Untether now checks `opencode --version` before each run and refuses 2.x with an install hint for the supported 1.x CLI (`opencode-ai`), keeping the chat's saved session.
- **No silent approvals when Claude Code downgrades `auto`** ([#751](https://github.com/littlebearapps/untether/issues/751)). On a model without auto mode (such as Haiku), Claude Code quietly runs `auto` as `default`; Untether used to approve those permission requests automatically. It now shows `⚠️ Asked for auto mode — Claude Code is running default`, logs `claude.permission_mode.mismatch` and sends the requests to Telegram.
- **File deny globs match at the project root and at any depth** ([#831](https://github.com/littlebearapps/untether/issues/831)). With the default `deny_globs`, a project-root `key.pem`, `id_rsa`, `.env.local`, `.npmrc`, `.netrc` or `.ssh/config` was not denied, and nothing deeper than one level under `.ssh/` was. Matching is now strictly more denying for `/file get`, `/file put`, outbox delivery, `/browse`, webhook `file_write` and cron `file_read`; the `.git` rule is case-insensitive. A project-root `.env.example` is now denied too.
- **Outbox delivery stays inside the project and sends only fresh files** ([#924](https://github.com/littlebearapps/untether/issues/924)). Only files written or copied into `.untether-outbox/` during the run are sent; leftovers from earlier sessions are archived to `.untether-outbox/.skipped/` instead of being attached to an unrelated answer. An `outbox_dir` containing `..` now fails config load, and an outbox that resolves outside the project (for example a symlinked `.untether-outbox`) is never scanned or archived.
- **Deny globs follow symlinks** ([#390](https://github.com/littlebearapps/untether/issues/390)). `/file put` and `/file get` check the path a request resolves to as well as the path requested, so an in-root symlink (e.g. `docs/x` → `.git/hooks`) can no longer route around `.git/**` or `.env`.
- **`/browse` needs a project root** ([#389](https://github.com/littlebearapps/untether/issues/389), [#210](https://github.com/littlebearapps/untether/issues/210)). It no longer falls back to the process working directory (`$HOME` under systemd), applies the deny globs and hidden-path rules to listings and previews, resolves symlinks before its containment check, and scopes its button ids per chat.
- **Log redaction widened** ([#800](https://github.com/littlebearapps/untether/issues/800), [#679](https://github.com/littlebearapps/untether/issues/679)). Process titles are scanned in full, and bearer credentials, JWTs and `api_key=` / `token=` / `secret=` / `password=` values are redacted; `ssrf.*` log lines redact URL userinfo.
- **Dependency advisories** — `anyio` 4.15.1 (CVE-2026-63374, CVE-2026-64847; [#773](https://github.com/littlebearapps/untether/issues/773)) and `aiohttp` 3.14.3 (`PYSEC-2026-3545`/`3546`/`3547`) in the lockfile.

See the [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md) (v0.36.0 section) for the full entry list.

Notes for v0.35.3 and earlier are in the [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md); those releases no longer receive fixes.

## Disclosure policy

We follow coordinated disclosure. We ask that you:
1. Allow us reasonable time to investigate and fix the issue
2. Do not exploit the vulnerability beyond what is needed for the report
3. Do not disclose publicly until a fix is available

We credit reporters in the release notes (unless you prefer to remain anonymous).
