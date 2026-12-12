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

v0.36.3 is a security release. Most installs need no config change; the few that do are in [Upgrading to v0.36.3](docs/how-to/update.md#upgrading-to-v0363) (above all: hosts that use Antigravity's Ask me must run `untether agy-gate install` again after upgrading).

**Who can do what in a shared bot**

- **Host operators and approvers** ([#1589](https://github.com/littlebearapps/untether/issues/1589), [#1133](https://github.com/littlebearapps/untether/issues/1133)). Optional `admin_user_ids` limits `/restart`, `/auth codex` and pausing or resuming every trigger to the users you list, and `approver_user_ids` limits who can answer approvals, plan cards and questions, scheduled runs included. Both are empty by default, which changes nothing. See [Security → Restrict access](docs/how-to/security.md#restrict-access).
- **`/auth codex` only in a private chat** ([#1582](https://github.com/littlebearapps/untether/issues/1582)). The Codex sign-in code is never posted into a group, a group admin is still checked, and `codex login` (and the sign-in checks behind `/stats auth`) get Codex's filtered environment instead of Untether's whole environment. When Codex is already signed in, `/auth codex` asks for `/auth codex confirm` first and puts the previous sign-in back unless the new one succeeds ([#1655](https://github.com/littlebearapps/untether/issues/1655)).
- **Replies route only from the bot's own messages** ([#1583](https://github.com/littlebearapps/untether/issues/1583)). A resume or `dir:` line in someone else's message can no longer send your reply to another project, branch or session; that text reaches the agent only as reference.
- **Changing a chat's or topic's project needs a group admin** ([#1588](https://github.com/littlebearapps/untether/issues/1588)). `/ctx set`, `/ctx clear` and `/topic` are admin-only in groups, and a project directive from anyone else runs that one message in the project without rebinding the topic.
- **`/cmd@other_bot` reaches only that bot** ([#1590](https://github.com/littlebearapps/untether/issues/1590)). In a group with several Untether bots, a command or directive addressed to one bot is ignored by the others.

**Claude Code**

- **`auto` no longer pre-approves Bash, Edit and Write** ([#1577](https://github.com/littlebearapps/untether/issues/1577)). A chat on `auto` sends only `Read` from the default allowlist, so when Claude Code can't honour `auto` and runs `default` instead, those tools ask. An `allowed_tools` you set yourself is sent as written.
- **Approval cards show what Approve allows** ([#1586](https://github.com/littlebearapps/untether/issues/1586)). Bash commands are shown up to 1,000 characters with a note of how much is hidden, a request to run outside the sandbox gets a ⚠️ line, other tools show their input as a short `json` block, and bidi and zero-width characters are shown as escapes. Cards show the input as the tool will receive it, without redaction, so you can judge it.
- **Approval answers reach only their own session** ([#1306](https://github.com/littlebearapps/untether/issues/1306), [#1305](https://github.com/littlebearapps/untether/issues/1305)). An answer or automatic reply is written only to the Claude Code process of the session it belongs to, never to another chat's, and a pending request's tool input is dropped from memory when its session ends.
- **Steering is tied to the chat that owns the session** ([#1591](https://github.com/littlebearapps/untether/issues/1591)). A steer that names a session id goes into the running process only from the chat (and topic) that last ran it; from anywhere else it queues with a notice and runs as its own resume afterwards.
- **`--allow-account-switch` is refused in `extra_args`** ([#1639](https://github.com/littlebearapps/untether/issues/1639)), since Untether resumes session ids that can come from a chat.

**Codex and Antigravity**

- **Codex never writes in a project it doesn't trust** ([#1581](https://github.com/littlebearapps/untether/issues/1581)). On app-server, only a `trust_level = "trusted"` project gets a writable sandbox; an untrusted one runs Full auto, Ask me and Auto-review read-only with the ⚠️ row.
- **Codex `-c` overrides are checked as Codex reads them** ([#1602](https://github.com/littlebearapps/untether/issues/1602)). The `extra_args` check decodes keys and values as TOML, so an escaped spelling of a sandbox or approval bypass is refused like the plain one.
- **Antigravity Ask me fails closed when the gate hook fails** ([#1476](https://github.com/littlebearapps/untether/issues/1476)). From agy 1.5.25, agy runs a tool whose hook crashes or times out; Untether's plugin (version 3) now answers deny for every failure it can see. Run `untether agy-gate install` after upgrading, or Ask me stays refused.

**Files, outbox and state**

- **File deny globs ignore case and cover more secret files** ([#1592](https://github.com/littlebearapps/untether/issues/1592)). `.ENV`, `ID_RSA` or `a/.SSH/config` are now refused like their lower-case names (on macOS they open the same files), and the defaults add `.dev.vars`, `.aws/credentials`, `credentials.json`, `.git-credentials`, `.pgpass`, `id_ecdsa`, `id_dsa`, `*.p12` and `*.pfx`, and Antigravity's Ask me gate asks before editing any of them ([#1663](https://github.com/littlebearapps/untether/issues/1663)). Agent config files (`.claude/**`, `.mcp.json`, `CLAUDE.md`…) are a recommended addition you opt in to: see [Security → Agent configuration files](docs/how-to/security.md#agent-configuration-files-recommended-addition).
- **Each run has its own outbox folder** ([#1594](https://github.com/littlebearapps/untether/issues/1594)). Agents write to `.untether-outbox/run-<hash>/`, named in the preamble, so two chats or triggers on one project can't receive each other's files.
- **Outbox files are read once, safely** ([#1593](https://github.com/littlebearapps/untether/issues/1593)). A file swapped for a link, a pipe or something too large after the scan is skipped, and control characters in file names are neutralised so a name can't disguise its type.
- **Long upload names can't stop the bot** ([#1578](https://github.com/littlebearapps/untether/issues/1578)). A file name over 255 bytes is refused (`file name is too long.`) instead of crashing the bot on Python 3.12 and 3.13.
- **State files are private** ([#1595](https://github.com/littlebearapps/untether/issues/1595)). The JSON state beside `untether.toml` (undelivered final answers, `/loop` prompts, session ids) is written `0600` in a `0700` folder whatever the service umask, and the config-permissions notice flags a readable state folder or file even when the config holds no secret.

**Triggers and loops**

- **Cron and webhook runs can't schedule a loop** ([#1576](https://github.com/littlebearapps/untether/issues/1576)). A Claude run started by a cron or webhook can no longer register a loop whose iterations would run attended, in the chat's own mode and without the trigger's limits. A loop schedule that can never fire (such as 31 February) is refused at once instead of stalling the bot ([#1598](https://github.com/littlebearapps/untether/issues/1598)).
- **Webhook file actions can't write files that run code** ([#1584](https://github.com/littlebearapps/untether/issues/1584)). `file_write` and multipart uploads refuse agent config, shell start-up files, Untether's own config and similar paths (case-insensitively), a payload value can't choose a subpath, uploads honour `on_conflict`, and the saved path is set by the server. There is no allow setting: point such a webhook at another path.
- **Unauthenticated webhooks stay refused across reloads** ([#1585](https://github.com/littlebearapps/untether/issues/1585)). A reload checks `auth = "none"` against the address the server is really bound to as well as the edited settings; making a public server private needs a restart.
- **Slow servers can't stall crons** ([#1587](https://github.com/littlebearapps/untether/issues/1587)). A cron fetch's `timeout_seconds` and a forward's 15 s now cap the whole request, and fetch bodies stop at `max_bytes`.
- **A correct webhook credential is always accepted** ([#1596](https://github.com/littlebearapps/untether/issues/1596)). One sender on a shared address can no longer lock out the real sender; wrong credentials over the failed-auth budget still get `429`. Use a long random secret, since guessing is now bounded by its strength.
- **Webhooks on engines without an approval step need an opt-in under strict defaults** ([#1597](https://github.com/littlebearapps/untether/issues/1597)). With `webhook_defaults = "strict"`, a webhook on Pi, OpenCode or another engine with no safe mode needs `allow_unsafe_permission_mode = true`.
- **Webhook secrets never reach an engine** ([#1601](https://github.com/littlebearapps/untether/issues/1601)). A `secret_env` variable is withheld from engines even when its name matches the env allowlist, so an agent can't sign webhook calls itself.
- **Trigger ids show as code** ([#1549](https://github.com/littlebearapps/untether/issues/1549), [#1638](https://github.com/littlebearapps/untether/issues/1638)), so Telegram no longer turns a domain-shaped id into a link.

**Logs, CLI and releases**

- **One set of secret patterns for logs and error cards** ([#1599](https://github.com/littlebearapps/untether/issues/1599)). The log and the error-card, `/export` and `untether config` redactors each missed keys the other caught (Anthropic `sk-ant-…` keys in the log, bot tokens and `github_pat_…` on cards). Both now use the same patterns, which also cover Groq, GitLab, Slack, npm and AWS key shapes, OAuth `accessToken` values, `--api-key <value>` flags and any value under a credential-named key. Approval cards stay unredacted, so you see exactly what Approve runs.
- **Tracebacks no longer print local variables** ([#1579](https://github.com/littlebearapps/untether/issues/1579)). A failed `/usage` call could write the Claude Code OAuth token to the log; tracebacks are now plain, redacted like every other log field, and indented so they can't imitate a log line.
- **`untether config list/get` mask nested credentials** ([#1600](https://github.com/littlebearapps/untether/issues/1600)): header values, URL passwords and query values, and bearer tokens inside list items. `--show-secrets` still prints everything.
- **Release pipeline** ([#1580](https://github.com/littlebearapps/untether/issues/1580), [#1603](https://github.com/littlebearapps/untether/issues/1603), [#1604](https://github.com/littlebearapps/untether/issues/1604)). The PyPI publish job runs only from a `v*` tag and refuses a commit that isn't on the release branch; Dependabot updates land on their own only when they are patch or minor updates opened by Dependabot (GitHub Actions majors need a person); and the release-candidate install scripts download only the rc wheel from TestPyPI, taking every dependency from PyPI.

See the [CHANGELOG](https://github.com/littlebearapps/untether/blob/master/CHANGELOG.md) (v0.36.3 section) for the full entry list.

## Security improvements in v0.36.2

v0.36.2 tightens scheduled runs, secrets and engine environments, and adds Codex approvals on the app-server transport. Upgrade notes: [Upgrading to v0.36.2](docs/how-to/update.md#upgrading-to-v0362).

- **Claude's own "ask first" requests ask you** ([#882](https://github.com/littlebearapps/untether/issues/882)). In plan, auto and bypass-permissions chats, a `permissions.ask` rule, a hook that asks, a risky `rm` or an auto-mode escalation now shows Approve / Deny instead of being approved. Requests Claude Code marks as needing you at the session are denied in every mode. Approval prompts also show why Claude is asking ([#939](https://github.com/littlebearapps/untether/issues/939)).
- **Strict webhook defaults** ([#1118](https://github.com/littlebearapps/untether/issues/1118), [#1122](https://github.com/littlebearapps/untether/issues/1122)). Webhooks can set their own `permission_mode`, `model`, `reasoning` and `allowed_tools`. `[triggers] webhook_defaults = "strict"` skips a webhook with no project or a secret under 32 characters, and needs `allow_unsafe_permission_mode = true` for a mode that skips approvals. The default `compat` warns about each unsafe webhook; `strict` becomes the default in v0.37.0.
- **Secrets out of `untether.toml`, and the file kept private** ([#1219](https://github.com/littlebearapps/untether/issues/1219), [#1268](https://github.com/littlebearapps/untether/issues/1268)). Webhook secrets can come from `secret_env` or `secret_file`. Untether writes `untether.toml` and its backups owner-only and warns once when they're readable by others. `UNTETHER__*` overrides, the bot token included, no longer reach engines, and `untether config list/get` mask secrets unless you pass `--show-secrets` ([#1268](https://github.com/littlebearapps/untether/issues/1268)).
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
