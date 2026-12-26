# Webhooks and cron

Untether can start agent runs automatically from external events (webhooks) or on a schedule (cron). Both use the same engine pipeline as Telegram messages, so project routing, progress streaming, and cost tracking all work normally.

## Enable triggers

Triggers are off by default. Enable them in your config:

=== "untether config"

    ```sh
    untether config set triggers.enabled true
    ```

=== "toml"

    ```toml
    [triggers]
    enabled = true
    ```

When enabled, Untether starts a webhook server on `127.0.0.1:9876` and a cron tick loop.

## Set up a webhook

Webhooks accept HTTP POST requests and turn them into agent runs. Example: trigger a code review when GitHub sends a push event.

=== "toml"

    ```toml
    [[triggers.webhooks]]
    id = "github-push"
    path = "/hooks/github"
    auth = "hmac-sha256"
    secret = "whsec_your_github_secret"
    event_filter = "push"
    project = "myapp"
    engine = "claude"
    prompt_template = """
    Review push to {{ref}} by {{pusher.name}}.
    Repository: {{repository.full_name}}

    Check for bugs, security issues, and style problems.
    """
    ```

### How it works

1. GitHub sends a POST to `http://your-server:9876/hooks/github`
2. Untether verifies the HMAC signature against your secret
3. The `event_filter` checks the `X-GitHub-Event` header — only `push` events proceed
4. `{{ref}}` and `{{pusher.name}}` are substituted from the JSON payload
5. The rendered prompt is sent to Claude Code in the `myapp` project
6. A notification appears in your Telegram chat, and the run streams progress as usual

<!-- TODO: capture screenshot -->
<!-- <img src="../assets/screenshots/webhook-notification.jpg" alt="Webhook-triggered run with rendered prompt and agent progress" width="360" loading="lazy" /> -->

### Authentication

`auth` defaults to `bearer`, and every mode except `none` needs a `secret`. Choose one:

| Mode | Header | Use case |
|------|--------|----------|
| `bearer` | `Authorization: Bearer <token>` | Simple shared secret |
| `hmac-sha256` | `X-Hub-Signature-256` | GitHub webhooks |
| `hmac-sha1` | `X-Hub-Signature` | Legacy GitHub webhooks |
| `none` | (none) | Local testing only — since v0.35.4 **refused on non-loopback hosts** unless `[triggers] allow_unauthenticated_webhooks = true` ([#382](https://github.com/littlebearapps/untether/issues/382)), and on any host when `[triggers.server] exposed = true` ([#1119](https://github.com/littlebearapps/untether/issues/1119)) |

To keep the secret out of `untether.toml`, use `secret_env = "GITHUB_WEBHOOK_SECRET"` (a variable in Untether's environment) or `secret_file = "~/.untether/github-webhook.secret"` (a file only Untether's user can read, `chmod 600`) instead of `secret`. A missing variable or a file others can read skips that webhook with a notice. A `secret_env` variable is never passed to an engine, even when its name would pass the engine environment allowlist (such as `UNTETHER_GH_SECRET`), and stays withheld until restart after you remove the webhook ([#1601](https://github.com/littlebearapps/untether/issues/1601)). A `secret_file` is read when the config loads, so save `untether.toml` again (or restart) after rotating it. See [Security → Protect your bot token](security.md#protect-your-bot-token).

### Prompt templating

Use `{{field.path}}` to substitute values from the webhook JSON payload:

- **Nested paths**: `{{event.data.title}}`
- **List indices**: `{{items.0}}`
- **Missing fields**: render as empty strings (no error)

All webhook prompts are automatically prefixed with an untrusted-payload marker so the agent treats the content with appropriate caution.

### Test a webhook locally

The `github-push` webhook above uses HMAC and an `event_filter`, so a test request has to sign its body and send the event header (with no `X-GitHub-Event: push` header the server answers `200 filtered` and starts nothing):

```bash
BODY='{"ref": "refs/heads/main", "pusher": {"name": "alice"}}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac 'whsec_your_github_secret' | sed 's/^.* //')"
curl -X POST http://127.0.0.1:9876/hooks/github \
  -H "X-Hub-Signature-256: $SIG" \
  -H "X-GitHub-Event: push" \
  -H "Content-Type: application/json" \
  -d "$BODY"
```

For a `bearer` webhook, send `-H "Authorization: Bearer <secret>"` instead. A `202 Accepted` response means the run was dispatched.

!!! untether "Untether"
    ⚡ Trigger: webhook:github-push

    working · claude · 4s · step 1

Crons announce themselves the same way, as `⏰ Scheduled: cron:<id>`. The run's progress and final answer reply to that message. If Telegram can't be reached, the announcement is retried after 5 s and 30 s before the trigger is given up ([#758](https://github.com/littlebearapps/untether/issues/758)).

## Set up a cron schedule

Cron triggers fire on a schedule using standard 5-field cron syntax.

=== "toml"

    ```toml
    [[triggers.crons]]
    id = "daily-review"
    schedule = "0 9 * * 1-5"
    project = "myapp"
    engine = "claude"
    prompt = "Review open PRs and summarise their status."
    ```

This runs every weekday at 9:00 AM in the server's local time (usually UTC).

The parser supports numbers, `*`, ranges (`1-5`), lists (`1,15`) and steps on `*` or a range (`*/15`, `9-17/2`). It doesn't accept month or day names (`MON`, `JAN`), and a step on a single number (`5/15`) is not expanded. If both day-of-month and day-of-week are restricted, a day must match **both** (standard cron matches either). A malformed schedule is caught when the config loads (see [Cron syntax](#cron-syntax)); to check that a new one means what you intended, use `/ping` or the `/config` → ⏰ Triggers page, which describe it in words.

### Timezone

By default, cron schedules use the server's system time. Set `timezone` to
evaluate in a specific timezone:

=== "toml"

    ```toml
    [[triggers.crons]]
    id = "morning-review"
    schedule = "0 8 * * 1-5"
    timezone = "Australia/Melbourne"
    project = "myapp"
    engine = "claude"
    prompt = "Review overnight changes."
    ```

This fires at 8:00 AM Melbourne time (AEST/AEDT), adjusting automatically for
daylight saving. Use [IANA timezone names](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).

Set `default_timezone` in `[triggers]` to apply to all crons without repeating it:

```toml
[triggers]
enabled = true
default_timezone = "Australia/Melbourne"
```

Per-cron `timezone` overrides the global default. See the
[triggers reference](../reference/triggers/triggers.md#timezone-support) for details.

### Cron syntax

```
┌─── minute (0-59)
│ ┌─── hour (0-23)
│ │ ┌─── day of month (1-31)
│ │ │ ┌─── month (1-12)
│ │ │ │ ┌─── day of week (0-7, Sun=0 or 7)
* * * * *
```

Common patterns:

| Expression | Meaning |
|-----------|---------|
| `0 9 * * *` | Daily at 9:00 AM |
| `0 9 * * 1-5` | Weekdays at 9:00 AM |
| `*/15 * * * *` | Every 15 minutes |
| `0 */2 * * *` | Every 2 hours |
| `0 9,17 * * *` | At 9:00 AM and 5:00 PM |

Use numbers only: names like `MON` or `JAN` aren't supported. A schedule with a
mistake (the wrong number of fields, a value out of range such as minute `99`, a
step of `0`, or a range that runs backwards such as `5-1`) is caught when the config
loads: that cron is skipped and the Telegram notice names the bad field (see
[When a trigger entry is invalid](#when-a-trigger-entry-is-invalid)).

### Data-fetch crons

Crons can pull data from external sources before rendering the prompt:

=== "toml"

    ```toml
    [[triggers.crons]]
    id = "daily-issue-triage"
    schedule = "0 9 * * 1-5"
    engine = "claude"
    project = "my-app"
    prompt_template = "Open issues:\n{{issues}}\n\nReview and propose labels."

    [triggers.crons.fetch]
    type = "http_get"
    url = "https://api.github.com/repos/myorg/myapp/issues?state=open"
    headers = { "Authorization" = "Bearer ghp_your_token_here" }  # literal value — no {{env.NAME}} lookup
    parse_as = "json"
    store_as = "issues"
    ```

`prompt_template` belongs to the cron itself, so it must come before the `[triggers.crons.fetch]` header. Anything after the header is read as a fetch option, and an unknown key there fails the trigger config.

Header values are used literally — `{{…}}` placeholders in `url`, `headers` and `body` render as empty strings and there is no `{{env.NAME}}` lookup — so keep `untether.toml`'s permissions tight (`chmod 600`).

The fetch step runs before prompt rendering. Fetched data is injected into `prompt_template` via the `store_as` variable name. If the fetch fails, the default behaviour (`on_failure = "abort"`) sends a failure notification to Telegram and skips the agent run. An HTTP fetch fails once it has run for `timeout_seconds` (default 15, at most 60) in total, however slowly the server answers, or once its body passes `max_bytes` (default 10 MB) ([#1587](https://github.com/littlebearapps/untether/issues/1587)).

Fetch types: `http_get`, `http_post`, `file_read`. See the
[triggers reference](../reference/triggers/triggers.md#data-fetch-crons) for all options.

## Non-agent webhook actions

Webhooks can perform lightweight actions without spawning an agent:

=== "toml"

    ```toml
    # Archive webhook payloads to disk
    [[triggers.webhooks]]
    id = "data-ingest"
    path = "/hooks/ingest"
    auth = "bearer"
    secret = "whsec_..."
    action = "file_write"
    file_path = "~/data/incoming/batch-{{batch_id}}.json"  # {{…}} fields come from the payload
    notify_on_success = true

    # Send a Telegram notification
    [[triggers.webhooks]]
    id = "stock-alert"
    path = "/hooks/stock"
    auth = "bearer"
    secret = "whsec_..."
    action = "notify_only"
    message_template = "📈 {{ticker}} hit {{price}}"
    ```

Action types: `agent_run` (default), `file_write`, `http_forward`, `notify_only`. Template fields come only from the webhook payload; there are no built-in variables such as a date.

What a `file_write` or a [multipart upload](../reference/triggers/triggers.md#multipart-file-uploads) may write:

- Not a secret: the path, like a cron `file_read` fetch, is checked at any depth and in any letter case against the default `[transports.telegram.files] deny_globs` list (`.git/**`, `.env`, `**/.env.*`, `**/*.pem`, `**/*.key`, `**/id_rsa`, `**/.ssh/**`, `**/.netrc` and the rest), so a templated path can't land in `.git/hooks`, `~/.ssh` or `.env.local` ([#831](https://github.com/littlebearapps/untether/issues/831), [#906](https://github.com/littlebearapps/untether/issues/906), [#1592](https://github.com/littlebearapps/untether/issues/1592)). Triggers always use the default list; a `deny_globs` value you set yourself does not change it.
- Not a file that runs code or configures an agent (`CLAUDE.md`, `AGENTS.md`, `.mcp.json`, `.claude/`, `.github/workflows/`, shell start-up files such as `.bashrc`, `.config/systemd/`, Untether's own config and the like), in any letter case. There is no setting to allow these: a webhook that wrote one before v0.36.3 is refused, so point it at another path ([#1584](https://github.com/littlebearapps/untether/issues/1584)).
- A payload value that fills a path must be one path segment (no `/`), so the sender can't pick a subdirectory.
- `on_conflict` (`overwrite`, `append_timestamp`, `error`) applies to uploads as well as `file_write`, and a target that is a directory is refused. A refused upload gets a `400` that gives the reason but not the server path.

The full deny list and limits are in the [triggers reference](../reference/triggers/triggers.md#file_write).

## Chat routing

Each webhook and cron can specify where the Telegram notification appears:

- Set `chat_id` to post in a specific chat
- If omitted, uses the default chat from `[transports.telegram]` — even when `project` is set. A project's bound chat is **not** used, so add `chat_id` to post in the project's chat. Untether logs `trigger.cron.chat_fallback` / `trigger.webhook.chat_fallback` once when a project-only trigger will post to a different chat than the project's ([#894](https://github.com/littlebearapps/untether/issues/894))
- Set `project` to run in a specific project's working directory
- Set `engine` to pick the engine. Without it, a trigger with a `project` runs on that project's `default_engine` (since v0.36.0 — it used to fall back to the global default, [#862](https://github.com/littlebearapps/untether/issues/862)), and one without a project uses the global `default_engine`

## Server configuration

=== "toml"

    ```toml
    [triggers.server]
    host = "127.0.0.1"     # bind address (use reverse proxy for internet)
    port = 9876            # listen port
    rate_limit = 60        # max requests per minute
    max_body_bytes = 1048576  # 1 MB max payload
    ```

### Behind a tunnel or reverse proxy

A Cloudflare Tunnel, ngrok, nginx or Caddy in front of a `127.0.0.1` bind makes the server public, even though Untether only sees loopback connections. Tell Untether so ([#1119](https://github.com/littlebearapps/untether/issues/1119)):

=== "toml"

    ```toml
    [triggers.server]
    host = "127.0.0.1"
    exposed = true                          # refuse auth = "none" webhooks
    trusted_proxy_header = "CF-Connecting-IP"  # Cloudflare; "X-Real-IP" for nginx
    ```

- `exposed = true` refuses `auth = "none"` webhooks whatever the bind address (`allow_unauthenticated_webhooks` no longer opts back in).
- `trusted_proxy_header` names the header your proxy sets to the real client address. Untether reads it only with `exposed = true` and only from a loopback connection, and uses it for the failed-auth budget and the `remote` field in its logs, so one client sending bad secrets is throttled without throttling the others. Only name a header your proxy overwrites on every request (Cloudflare always sets `CF-Connecting-IP`; with nginx add `proxy_set_header X-Real-IP $remote_addr;`).
- `trusted_proxy_header` and turning `exposed` on hot-reload. Turning `exposed` off needs a restart: until then the running server keeps refusing `auth = "none"` webhooks, and the reload logs `config.reload.restart_required key=triggers.server` ([#1585](https://github.com/littlebearapps/untether/issues/1585)). Rate limiting per client still belongs at the edge (your proxy or Cloudflare): Untether's own `rate_limit` can't tell clients apart without the header.

The server includes a health endpoint at `GET /health` for uptime monitoring. While the master pause toggle is active (see [Pause and resume all triggers](#pause-and-resume-all-triggers)) it returns `{"status": "paused", "paused": true}` so external monitors can distinguish "paused but up" from "down".

## Pause and resume all triggers

Untether ships a master pause toggle ([#294](https://github.com/littlebearapps/untether/issues/294)) that gates **both** crons and webhooks at once — useful when deploying, debugging, or muting overnight without editing config:

* **`/config` home page** shows a one-button toggle row at the bottom whenever triggers are configured.
* **`/config` → `⏰ Triggers`** opens a dedicated page with state, per-chat counts, and a Pause/Resume button. It also lists per-chat crons and webhooks with last-fired times.
* While paused: cron loop skips ticks, webhooks return `503 triggers paused` with `Retry-After: 60`, `/health` returns `paused: true`, and `/ping` shows `⏸ triggers paused: … (suspended)`.
* `run_once` crons are not consumed during the pause and fire on the next matching tick after resume.

Pause is **in-memory only** — restart auto-resumes (the safe default). For a durable shutoff, set `[triggers] enabled = false` in `untether.toml` instead.

## Hot-reload configuration

When `watch_config = true` is set in your top-level config, you can add, remove, or modify
webhooks and crons by editing `untether.toml` — changes are applied automatically without
restarting Untether. Active runs are not interrupted.

For example, to add a new cron, just edit the TOML and save:

```toml
[[triggers.crons]]
id = "new-task"
schedule = "0 14 * * 1-5"
prompt = "Check the deployment status"
timezone = "Australia/Melbourne"
```

The new cron will start firing on the next minute tick. Similarly, new webhooks become
accessible immediately, and removed webhooks start returning 404.

!!! note
    Server settings (`host`, `port`, `rate_limit`, `max_body_bytes`) still require a
    restart (`trusted_proxy_header` and turning `exposed` on hot-reload; turning `exposed` off needs a restart, [#1585](https://github.com/littlebearapps/untether/issues/1585)), and so does turning `enabled` from off to on. Turning `enabled` off applies
    straight away (crons stop and webhook paths return 404). See the [Triggers reference — Hot-reload](../reference/triggers/triggers.md#hot-reload)
    for the full list.

### When a trigger entry is invalid

Each `[[triggers.crons]]` and `[[triggers.webhooks]]` entry is checked on its own
([#1117](https://github.com/littlebearapps/untether/issues/1117)). An entry with a
mistake (a missing `prompt`, a typo in a key, a bad cron `schedule`
([#1144](https://github.com/littlebearapps/untether/issues/1144)), or a key your
installed version doesn't know yet) is skipped and the others keep running. Untether logs
`triggers.trigger_invalid` and posts a notice in Telegram naming the skipped trigger
and what's wrong with it. A skipped webhook is switched off, so its old secret stops
working too.

A mistake that affects every trigger still stops them all: a bad `[triggers.server]`
value, an unknown key directly under `[triggers]`, or two entries with the same `id`
(or webhooks with the same `path`). At startup nothing runs (`triggers.init_failed`).
On a reload the previous crons and webhooks keep running (`config.reload.triggers_failed`),
and the Telegram notice names every webhook whose **old secret is still accepted**, so
a secret you were rotating doesn't stay live without you knowing.

The notices only say the other triggers "started normally" or "reloaded normally"
when they really are running
([#1146](https://github.com/littlebearapps/untether/issues/1146)). If the triggers
failed at startup, or the webhook server didn't start, saving a fix can't start them:
the notice says to restart instead, and the restart notice names the reason
(`triggers failed at start-up`). An `auth = "none"` webhook refused by `exposed = true`
is announced the same way (see [Behind a tunnel or reverse proxy](#behind-a-tunnel-or-reverse-proxy)).

!!! tip "Upgrade first, then edit"
    When a new version adds a trigger key, install it before you add the key to
    `untether.toml`. An older version rejects a key it doesn't know (now only that one
    trigger is skipped).

## One-shot crons with `run_once`

Set `run_once = true` on a cron to fire once then auto-disable:

```toml
[[triggers.crons]]
id = "deploy-check"
schedule = "0 15 * * *"
prompt = "Check today's deployment status"
run_once = true
```

After the cron fires, the `triggers.cron.run_once_completed` log line confirms the removal, and the startup message counts it separately from scheduled crons ([#809](https://github.com/littlebearapps/untether/issues/809)). Fired state is persisted to `run_once_fired.json` (sibling of `untether.toml`), so the cron is skipped across config reloads and process restarts — the TOML entry is kept for history but won't refire. Turning `[triggers]` off and on again, or an edit that briefly makes the entry invalid, doesn't re-arm it ([#1279](https://github.com/littlebearapps/untether/issues/1279)). To re-enable a one-shot, change its `id` or remove both the TOML entry and its record in `run_once_fired.json`.

A one-shot only counts as fired once its run is dispatched, or once its fetch step fails with `on_failure = "abort"` (the failure notice is the one fire). If the `⏰ Scheduled:` message can't be posted (a wrong `chat_id`, or a Telegram or network outage), nothing runs and the cron stays pending: Untether retries it once a minute for up to 15 minutes, then gives up and logs `triggers.cron.run_once_lost` at error level ([#893](https://github.com/littlebearapps/untether/issues/893)). The pending state is saved to `run_once_pending.json` next to `untether.toml`, so a restart during that window carries on retrying on the first minute after startup, and a restart after the window closed gives the cron up straight away. A pause during the window still gets one retry after you resume before the cron is given up.

## Autonomous crons in plan-mode chats (Claude)

A cron normally inherits the chat's permission mode, then the engine default: `[engines.claude] permission_mode`, or, if that's unset, Claude Code's non-interactive `-p` path, with no Telegram approvals or plan mode. Nobody can approve anything when a cron fires, so an unattended Claude run denies anything that would wait for a tap ([#835](https://github.com/littlebearapps/untether/issues/835)) — a cron that inherits `plan` ends with a plan instead of doing the work. **Give every Claude cron that should act unattended an explicit `permission_mode`.** Set `permission_mode = "auto"` on the cron to override:

```toml
[[triggers.crons]]
id = "overnight-review"
schedule = "0 6 * * *"
chat_id = -1001234567890
engine = "claude"
prompt = "Review overnight PRs and reply with a summary."
permission_mode = "auto"
```

!!! warning "`auto` changed meaning in v0.36.0"
    Before v0.36.0, `permission_mode = "auto"` meant plan mode with the plan gate auto-approved. It now selects Claude Code's own classifier-gated auto mode, which has no plan phase. Existing crons keep running but behave differently — set `"plan-auto"` to restore the previous behaviour. Untether logs one warning at startup, and again if a config reload changes the list, naming every engine setting and cron that uses `"auto"`.

!!! warning "Unattended runs deny instead of waiting"
    Cron and webhook runs never wait on an approval button nobody can tap ([#835](https://github.com/littlebearapps/untether/issues/835)). In `default` / `manual` / `acceptEdits` (what `/planmode off` sets) any tool the mode would ask about is denied; in `plan` the plan approval and the file-changing tools (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `Bash`) are denied; in `auto`, `dontAsk` and `bypassPermissions` only the requests the CLI still asks about (an `ask` rule, a hook's `ask`, a tool that needs a person, auto mode falling back after repeated blocks) are denied; with diff preview on, an edit awaiting its diff approval is denied. Questions are always denied. Claude is told to carry on without the denied action or stop and report; the final lists the denials (`🔒 unattended (cron:<id>) · denied …`) and each logs `permission.unattended_deny`. A reply to the run's message continues in an attended session with normal buttons. `/at` runs keep their buttons. An unattended run also can't schedule a loop, even with Loop mode on ([#1576](https://github.com/littlebearapps/untether/issues/1576)). For hands-off crons set `permission_mode` to `plan-auto`, `auto` or `bypassPermissions` (or pre-approve the tools). The first denial for each trigger adds a 💡 hint that names where the run's mode came from: the chat's `/planmode`, `[claude] permission_mode` in `untether.toml` (when the chat has none set), the trigger's own `permission_mode`, or, for a webhook, `webhook_defaults = "strict"` ([#1701](https://github.com/littlebearapps/untether/issues/1701)) or the guard that never lets it inherit `bypassPermissions`. Startup logs `trigger.unattended_approval_risk` for crons set to an asking mode, and the startup message lists them.

!!! note "Webhooks without their own `permission_mode`"
    A webhook with no `permission_mode` of its own uses its chat's `/planmode`, then the engine default (or, with `webhook_defaults = "strict"`, the engine's asking mode) — so a webhook into a `plan` (or `/planmode off`) chat has its approvals denied the same way. Give the webhook its own `permission_mode` (with `engine`) if it should act on its own, or set the chat's mode with `/planmode plan-auto` or `/planmode auto`; see [Webhook run options](#webhook-run-options) ([#1122](https://github.com/littlebearapps/untether/issues/1122)). Webhooks aren't listed in the startup message.

!!! warning "Webhooks never inherit bypass"
    A webhook's prompt is built from the request it receives, so since v0.36.1 a Claude webhook run never inherits `bypassPermissions`: not from the chat's permission mode, `[engines.claude] permission_mode` or `dangerously_skip_permissions = true`. It runs in `default` mode instead, so anything that would ask for approval is denied, and Untether logs `claude.webhook_bypass_downgraded` once per webhook ([#1142](https://github.com/littlebearapps/untether/issues/1142)). Antigravity webhook runs never inherit Full access or Ask me: a chat's Full access or Ask me runs them as Workspace (a webhook's own `permission_mode` can set them; `full` needs `allow_unsafe_permission_mode = true`). A Codex webhook whose mode Untether doesn't recognise runs `safe` (read-only sandbox) instead of full auto (`codex.webhook_unknown_mode_safe`).

    Crons still inherit the chat's or engine's mode. At startup (and when a reload changes the list) Untether logs:

    - `trigger.cron.inherits_bypass` — a cron with no `permission_mode` of its own that inherits Claude's `bypassPermissions` (it keeps it) or Antigravity's Full access (it runs as Workspace). Set `permission_mode` on the cron to make the choice explicit
    - `trigger.webhook.no_project` — an `agent_run` webhook with no `project`, which runs in Untether's own working directory
    - `trigger.webhook.preapproved_tools` — an `agent_run` webhook whose Claude mode never asks (`plan`, `plan-auto`, `auto`, `dontAsk`, or no mode at all) while `[engines.claude] allowed_tools` pre-approves `Bash`, `Edit` or `Write` (the default list does, except in `auto`, where only its `Read` is sent, [#1577](https://github.com/littlebearapps/untether/issues/1577)). Use a prompting mode for the webhook's chat or narrow `allowed_tools`. If you set `allowed_tools` yourself, it applies even in prompting modes, so this also fires for a webhook in a `default`, `manual` or `acceptEdits` chat, or one whose bypass mode was downgraded to `default`; remove `Bash`, `Edit` and `Write` from the list to stop those tools running without an approval
    - `trigger.webhook.no_approval_engine` — an `agent_run` webhook that runs on an engine other than Claude, Codex or Antigravity (Pi, OpenCode, …) without `allow_unsafe_permission_mode = true` ([#1597](https://github.com/littlebearapps/untether/issues/1597))
    - `trigger.webhook.inherits_full_auto` — (`compat` only) a Codex webhook with no `permission_mode` of its own in a chat set to Full auto

    These are warnings only. For webhooks, `[triggers] webhook_defaults = "strict"` turns them into safe defaults, and becomes the default in v0.37.0; see [Webhook run options](#webhook-run-options).

Precedence (Claude and Antigravity): cron `permission_mode` > the chat's own mode (`/planmode`, or Antigravity's permission mode) > engine config default. Every run whose cron value differs from the chat's own setting logs `trigger.cron.permission_mode_override` for staging observability. Valid values: `default` (alias `manual`), `plan`, `plan-auto`, `auto`, `acceptEdits`, `dontAsk`, `bypassPermissions`. On a Codex trigger (with `engine = "codex"`) the valid values are `auto` (Full auto), `safe` (Codex's read-only sandbox, [#830](https://github.com/littlebearapps/untether/issues/830)) and, on the app-server transport, `ask`, `ask-writes`, `review`, `plan` and `plan-auto`; a typo makes that trigger invalid. Codex never asks in an unattended run: Safe and Ask before writes stay read-only and the final says so once (`🔒 unattended … · read-only`), and a plan-mode run posts its plan with a 🔒 footer and no card. A Codex webhook whose mode Untether doesn't recognise runs `safe` ([#1142](https://github.com/littlebearapps/untether/issues/1142)). On an Antigravity cron the valid values are `workspace`, `full`, `ask` and `plan`; a cron runs with Full access or Ask me only when it sets `permission_mode = "full"` or `"ask"` itself, and a webhook the same way (`full` also needs `allow_unsafe_permission_mode = true`, [#1118](https://github.com/littlebearapps/untether/issues/1118)). An unattended Ask me run denies everything that would need a tap, and a Plan first run only posts its plan ([#980](https://github.com/littlebearapps/untether/issues/980), [#981](https://github.com/littlebearapps/untether/issues/981)). A scheduled Antigravity run is also held when the project's agy hooks, plugins or MCP config changed since someone last ran Antigravity there from the chat; send a message in the chat to release it. Gemini (deprecated) passes it through as `--approval-mode`; OpenCode, Pi and AMP ignore the field — full coverage is tracked in [#332](https://github.com/littlebearapps/untether/issues/332). See [Schedule tasks — Autonomous crons](schedule-tasks.md#autonomous-crons-in-plan-mode-chats-claude) for the everyday framing.

## Per-cron model and effort

`model` and `reasoning` on a `[[triggers.crons]]` entry pick the model and effort (reasoning) for that scheduled run only, winning over the chat's `/model` and reasoning setting; unset inherits as before ([#743](https://github.com/littlebearapps/untether/issues/743)):

```toml
[[triggers.crons]]
id = "nightly-triage"
schedule = "0 6 * * *"
engine = "claude"
model = "sonnet"
reasoning = "low"
permission_mode = "auto"
prompt = "Triage new issues."
```

Set `engine` alongside `model` so the name matches the engine. `reasoning` is checked against the engine's levels at config load when `engine` is set (Claude `low`…`max`; Codex `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent`; Antigravity `low`…`max`; Pi `off`…`max`; OpenCode takes any variant name its provider knows) — a bad value makes that cron invalid, the way a bad `permission_mode` does, so it is skipped and named in the Telegram notice while the other triggers keep running (see [When a trigger entry is invalid](#when-a-trigger-entry-is-invalid)). A reply to the cron's message runs on the chat's model. Logs: `trigger.cron.model_override`, `trigger.cron.reasoning_override`. Webhooks take the same `model`, `reasoning` and `permission_mode` keys (logged as `trigger.webhook.*_override`), plus `allowed_tools`; see [Webhook run options](#webhook-run-options) ([#1122](https://github.com/littlebearapps/untether/issues/1122)). See [Schedule tasks — Pick a model per cron](schedule-tasks.md#pick-a-model-per-cron).

## Webhook run options

An `agent_run` webhook can set the same run options as a cron
([#1122](https://github.com/littlebearapps/untether/issues/1122)), and should,
because its prompt comes from the request payload:

```toml
[triggers]
webhook_defaults = "strict"   # safe defaults; the default from 0.37.0

[[triggers.webhooks]]
id = "qa-after-deploy"
path = "/hooks/qa"
project = "myapp"
engine = "claude"
auth = "hmac-sha256"
secret = "…from openssl rand -hex 32…"
permission_mode = "auto"
allowed_tools = ["Read", "Grep", "Glob"]   # [] pre-approves nothing
model = "sonnet"
prompt_template = "A deploy landed: {{deploy.head_sha}}."
```

`permission_mode` on a webhook needs `engine`. A mode that skips every
approval (Claude `bypassPermissions`, Antigravity `full`, Codex `auto`) also
needs `allow_unsafe_permission_mode = true`. With `webhook_defaults =
"strict"`, a webhook without its own mode runs in one that asks (Claude
`default`, Codex `safe`, Antigravity Workspace) and pre-approves no Claude
tools; one without a `project` or with a secret under 32 characters is
skipped, and so is a webhook on any engine other than Claude, Codex or Antigravity (Pi, OpenCode, the deprecated Gemini CLI and AMP, plugin engines)
unless it sets `engine` and `allow_unsafe_permission_mode = true`. A webhook
with no `engine` whose project runs on one of those engines is refused each
time it fires, with a ⏹ notice in the chat
([#1597](https://github.com/littlebearapps/untether/issues/1597)). Until you set it, Untether warns once about each webhook that strict
would change ([#1118](https://github.com/littlebearapps/untether/issues/1118)).
See [Webhook safe defaults](../reference/triggers/triggers.md#webhook-safe-defaults).

## Per-trigger environment and Claude agent

A cron or `agent_run` webhook can hand its runs a few environment variables and
a named Claude Code agent, for "role desk" runs without a separate project
([#1121](https://github.com/littlebearapps/untether/issues/1121)):

```toml
[[triggers.crons]]
id = "qa-desk"
schedule = "0 9 * * 1-5"
project = "myapp"
engine = "claude"
env = { APP_SESSION_ROLE = "qa" }
agent = "qa-desk"
permission_mode = "auto"
prompt = "Run the morning QA pass."
```

The run's engine process gets `APP_SESSION_ROLE=qa` (a project hook can read it)
and Claude starts with `--agent=qa-desk`. `agent` needs `engine = "claude"`.
`env` works with every engine, but only adds names: the service's own and
engine-managed variables (`PATH`, `HOME`, `LD_*`, provider keys, `CLAUDE_*`,
`UNTETHER_*`, …) are refused at config load, and that entry is skipped with a
notice. Values are literal text, never filled from a webhook payload. Don't put
secrets in `env`: values are visible in the process environment; pass a secret
through with `[security] env_extra_allow` instead. A reply to the run uses the
chat's own settings, without the variables or the agent.

## Limit a trigger's turns, cost and time

An unattended run can be capped so a stuck or chatty one can't run up a bill
([#1125](https://github.com/littlebearapps/untether/issues/1125)):

```toml
[[triggers.crons]]
id = "inbox-watch"
schedule = "*/30 * * * *"
project = "myapp"
chat_id = -1001234567890
engine = "claude"
permission_mode = "auto"
max_turns = 8
max_budget_usd = 0.25
max_elapsed_s = 300
prompt = "Check the inbox and draft replies."
```

`max_turns` and `max_budget_usd` use Claude Code's own limits and need
`engine = "claude"`. `max_elapsed_s` (at least 30 seconds) works with every
engine: when it runs out, Untether stops the run and posts
`stopped: time limit` in place of the card, with a push notification. A run stopped by a limit is never silent, and the run
journal records `max_turns`, `max_budget` or `max_elapsed`. Details:
[Run budgets](../reference/triggers/triggers.md#run-budgets).

## Cap a trigger's runs per day and set quiet hours

A burst of events, or a watcher with a bug, can start an agent dozens of times
overnight. Two keys on any cron or `agent_run` webhook stop that
([#1568](https://github.com/littlebearapps/untether/issues/1568)):

```toml
[[triggers.webhooks]]
id = "ci-failures"
path = "/hooks/ci"
secret_env = "CI_HOOK_SECRET"
project = "myapp"
chat_id = -1001234567890
timezone = "Australia/Melbourne"
max_runs_per_day = 10
quiet_hours = "21:00-07:00"
prompt_template = "CI failed: {{summary}}"
```

- After 10 runs, more events are skipped until midnight in Melbourne. You get
  one silent message a day about it in your DMs with the bot, not in the
  project's chat.
- Between 21:00 and 07:00 nothing runs. The sender still gets a `200`, so it
  doesn't retry.

A cron can catch up in the morning instead: add `quiet_hours_mode = "defer"`,
and however often it was due overnight, it runs once at 07:00. Webhooks can't
defer, because Untether never stores a webhook's payload.

Set `timezone` on the trigger, or `default_timezone` for all of them. Without
either, the host's clock is used, which is often UTC, and quiet hours log a
warning.

**⏰ Triggers** in `/config` shows today's count and the window, such as
`runs=3/10 · quiet 21:00–07:00`. Details:
[Daily run cap and quiet hours](../reference/triggers/triggers.md#daily-run-cap-and-quiet-hours).

## Stay quiet when there's nothing to report

A watch cron can end without a message when the agent finds nothing
([#1220](https://github.com/littlebearapps/untether/issues/1220)):

```toml
[[triggers.crons]]
id = "pr-watch"
schedule = "*/15 * * * *"
project = "myapp"
chat_id = -1001234567890
quiet_unless_output = true
prompt = "Check for new PR review comments. If there are none, reply with exactly: [quiet] nothing new"
```

If the answer starts with `[quiet]`, the run's messages are deleted and nothing
is left in the chat. Errors, limits, denied tools and outbox files always post.
For a data-fetch cron, `skip_if_empty = true` under `fetch` skips the run
before it starts when the fetch returns nothing. Details:
[Quiet end](../reference/triggers/triggers.md#quiet-end).

## Delayed runs with `/at`

For ad-hoc one-shot delays, use the `/at` command directly in Telegram — no TOML edit required:

```
/at 30m Check the build status
/at 2h Review open PRs
/at 90s Run the test suite
```

Duration supports `Ns` / `Nm` / `Nh` with a 60s minimum and 24h maximum. Pending delays are cancelled via `/cancel` and lost on restart. Per-chat cap of 20 pending delays. The run uses the engine and project a plain message in that chat or topic would use at the moment you schedule it ([#950](https://github.com/littlebearapps/untether/issues/950)); see [Schedule tasks](schedule-tasks.md#one-shot-delays-with-at).

## Discovering configured triggers

Once triggers are configured, `/ping` in the targeted chat shows a summary:

```
🏓 pong — up 2d 4h 12m 3s
⏰ triggers: 1 cron (daily-review, 9:00 AM Mon–Fri (Melbourne))
```

Runs initiated by a trigger show their provenance in the meta footer:

```
🏷 opus 4.6 · plan · ⏰ cron:daily-review
```

See the [Triggers reference — Trigger visibility](../reference/triggers/triggers.md#trigger-visibility) for details.

Each cron and webhook run is also recorded as one JSON line in `triggers_runs.jsonl` next to `untether.toml`: the outcome, cost and rate-limit waits, never the prompt or the answer. The engine process gets `UNTETHER_TRIGGER` (`cron:<id>` or `webhook:<id>`) and `UNTETHER_RUN_ID` (one UUID per fire) in its environment, so a hook or script can tell which trigger started it. See [Run journal](../reference/triggers/triggers.md#run-journal) and [environment variables](../reference/env-vars.md).

## Security notes

- The server binds to localhost by default. Use a reverse proxy (nginx, Caddy) with TLS to expose it to the internet.
- All secret comparisons use timing-safe comparison.
- Rate limiting prevents abuse (token-bucket, per-webhook and global).
- Use a long random secret (for example `openssl rand -hex 32`). A `bearer` or HMAC secret shorter than 32 characters logs a `triggers.webhook.short_secret` warning at startup and on each reload; with `webhook_defaults = "strict"` the webhook is skipped ([#1117](https://github.com/littlebearapps/untether/issues/1117), [#1118](https://github.com/littlebearapps/untether/issues/1118)).
- Untether never writes a webhook secret to its logs or error messages, including when the webhook's entry is invalid.
- Failed auth attempts are budgeted per webhook and client address (`rate_limit` a minute). Failed attempts over the budget get `429` until it refills. Every request's credential is checked and the right secret is always accepted, so another sender on the same address (a shared SaaS egress address, a NAT) can't shut the webhook to you ([#1596](https://github.com/littlebearapps/untether/issues/1596)). That means the budget doesn't limit guessing: what stops it is a long random secret (Untether warns about a short one, and strict defaults refuse it). Signed senders (#1130) are the stronger follow-up.
- Behind a reverse proxy or tunnel on the same host (the usual setup), every request comes from a loopback address and shares one budget. Rate-limit at the proxy, or set `exposed = true` and `trusted_proxy_header` so Untether counts each client behind the proxy separately (see [Behind a tunnel or reverse proxy](#behind-a-tunnel-or-reverse-proxy)). Otherwise Untether ignores `X-Forwarded-For` and similar headers. A proxy that reaches Untether on a non-loopback address (for example a container network) is treated as one sender, so every client behind it shares one failed-attempt budget; keep the proxy on the same host. See [Triggers reference — Security](../reference/triggers/triggers.md#security).
- Webhook prompts are prefixed with an untrusted-payload marker.

## Related

- [Triggers reference](../reference/triggers/triggers.md) — full configuration reference with all options
- [Schedule tasks](schedule-tasks.md) — native Telegram scheduling (no server needed)
