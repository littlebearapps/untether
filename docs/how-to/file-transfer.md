# File transfer

Send files to your repo or pull results back — directly from Telegram on any device. Useful when you need to share a spec, screenshot, or config file with your agent without opening a terminal.

## Enable file transfer

=== "untether config"

    ```sh
    untether config set transports.telegram.files.enabled true
    untether config set transports.telegram.files.auto_put true
    untether config set transports.telegram.files.auto_put_mode "upload"
    untether config set transports.telegram.files.uploads_dir "incoming"
    untether config set transports.telegram.files.allowed_user_ids "[123456789]"
    untether config set transports.telegram.files.deny_globs '[".git/**", ".env", ".envrc", "**/*.pem", "**/.ssh/**"]'
    ```

=== "toml"

    ```toml
    [transports.telegram.files]
    enabled = true
    auto_put = true
    auto_put_mode = "upload" # upload | prompt
    uploads_dir = "incoming"
    allowed_user_ids = [123456789]
    deny_globs = [".git/**", ".env", ".envrc", "**/*.pem", "**/.ssh/**"]
    ```

Notes:

- File transfer is **disabled by default**.
- If `allowed_user_ids` is empty, private chats are allowed and group usage requires admin privileges.
- A file name over 255 bytes is refused with `file name is too long.` before anything is downloaded ([#1578](https://github.com/littlebearapps/untether/issues/1578)).
- Setting `deny_globs` **replaces** the built-in list. The defaults also cover `.env.*`, `*.key`, `*.p12`, SSH keys, `.netrc`, `.npmrc`, `.pypirc`, `.dev.vars`, `.aws/credentials`, `credentials.json` and other secret files, matched whatever their case ([#1592](https://github.com/littlebearapps/untether/issues/1592)); copy the full list from [Security → File transfer deny globs](security.md#file-transfer-deny-globs) and add to it rather than starting from the short example above.

## Upload a file (`/file put`)

Send a document with a caption:

```
/file put <path>
```

Examples:

```
/file put docs/spec.pdf
/file put /happy-gadgets @feat/camera assets/logo.png
```

If you send a file **without a caption**, Untether saves it to `incoming/<original_filename>`.

A brief Telegram network error while fetching the file is retried up to three times. If it still fails, the reply says the file wasn't saved and your caption wasn't sent, so you can send both again.

To stop an upload that is still under way, send `/cancel` (not as a reply) or `/new`: your files in that chat or topic aren't saved, a caption doesn't run, and the bot says what it dropped ([#1914](https://github.com/littlebearapps/untether/issues/1914)).

Files belong to the project and engine the chat or topic had when you sent them, several files sent together included. A `/ctx set` or `/agent set` right behind them only counts for what you send next ([#1960](https://github.com/littlebearapps/untether/issues/1960)).

!!! note "iOS: captions on documents"
    Telegram on iOS doesn't always show a caption field when sending files via the "File" picker — the file sends immediately. To add a `/file put <path>` caption on iOS, send photos (which always show the caption field) or use **Telegram Desktop / macOS**, which shows a caption field for all file types. Alternatively, skip the caption and let files auto-save to `incoming/`.

If the target file already exists, Untether auto-appends a numeric suffix (`_1`, `_2`, etc.) to avoid collisions — so `spec.pdf` becomes `spec_1.pdf`. If you re-send a file that is byte-for-byte identical to the one already saved (or to one of its numbered copies), Untether writes nothing and replies `already saved as … (identical)`; the agent is pointed at the existing file. Use `--force` to overwrite instead:

```
/file put --force docs/spec.pdf
```

!!! untether "Untether"
    saved `docs/spec.pdf` in `happy-gadgets` (42 kb)

!!! note "Path safety"
    Deny globs are checked against the path you give **and** the path it resolves to after following symlinks inside the project, so an in-root symlink can't route an upload into `.git/hooks` or onto `.env` ([#390](https://github.com/littlebearapps/untether/issues/390)). A refused path gets a reply naming the rule, such as ``path denied by rule: `**/.ssh/**` ``, with `(resolves to …)` added when a symlink led there. Paths that leave the project root are refused. If you upload through a symlinked folder, the confirmation shows the real path the file landed at (e.g. `inbox/a.txt` → `data/inbox/a.txt`).

<img src="../assets/screenshots/file-put.jpg" alt="Photos uploaded and auto-saved with confirmation" width="360" loading="lazy" />

## Fetch a file (`/file get`)

Send:

```
/file get <path>
```

Directories are zipped automatically. Zipping runs in the background, so a big folder doesn't hold up other chats, and the size cap is checked as each file streams in: a single huge file is refused once about the cap's worth has been read.

!!! note "Path safety"
    The same double check applies to downloads: `/file get cfg.txt` is refused when `cfg.txt` is a symlink to `.env`, and a symlinked directory is zipped with every member checked against its real path. The file (or archive) keeps the name you asked for ([#390](https://github.com/littlebearapps/untether/issues/390)).

Untether replies with the file as a Telegram document (no caption).

<img src="../assets/screenshots/file-get.jpg" alt="/file get response showing fetched file as a document" width="360" loading="lazy" />

## Agent-initiated delivery (outbox)

Agents can send files to you automatically — plan docs, generated images, scripts, data exports — without you having to request them. The agent writes files to its run's own folder inside `.untether-outbox/` (for example `.untether-outbox/run-3f9a2b1c4d5e/`) during its run, and Untether delivers them as Telegram documents when the run finishes.

```
┌─────────────┐    writes     ┌──────────────────┐    run ends    ┌───────────┐    sends     ┌──────────┐
│  Agent CLI   │ ──────────── │ .untether-outbox/ │ ────────────── │  Untether  │ ──────────── │ Telegram │
│ (any engine) │   files      │   plan.md         │   scan + send  │  outbox    │  📎 docs    │  client  │
└─────────────┘              │   diagram.svg     │                │  delivery  │             └──────────┘
                              └──────────────────┘                └───────────┘
```

Every new run receives a preamble telling it about the outbox and naming its own folder (follow-ups and steers sent into a live session don't repeat it, and keep the same folder; a resumed session is a new run, so its preamble names a new folder). Each run gets its own folder so two chats, topics or triggers working on the same project at once never receive each other's files ([#1594](https://github.com/littlebearapps/untether/issues/1594)). The agent decides which files to share — you receive them as Telegram document messages with `📎 filename (size)` captions, arriving just after the final text response.

### Configuration

Outbox delivery is enabled by default when file transfer is enabled:

=== "untether config"

    ```sh
    untether config set transports.telegram.files.outbox_enabled true
    untether config set transports.telegram.files.outbox_dir ".untether-outbox"
    untether config set transports.telegram.files.outbox_max_files 10
    untether config set transports.telegram.files.outbox_cleanup true
    ```

=== "toml"

    ```toml
    [transports.telegram.files]
    enabled = true
    outbox_enabled = true            # default: true (when files.enabled)
    outbox_dir = ".untether-outbox"  # relative to project root
    outbox_max_files = 10            # max files per run (1–50)
    outbox_cleanup = true            # delete sent files after delivery
    outbox_stale_policy = "archive"  # only for runs without their own folder, see below
    ```

All `outbox_*` settings hot-reload with `watch_config = true` — they're read again for every delivery. Turning `files.enabled` on for the first time still needs a restart.

### How agents use it

Agents receive instructions in their session preamble, which names the run's folder. They create it and write files using their standard tools:

```bash
mkdir -p .untether-outbox/run-3f9a2b1c4d5e
cp docs/plan.md .untether-outbox/run-3f9a2b1c4d5e/
cp output/diagram.svg .untether-outbox/run-3f9a2b1c4d5e/
```

Files written straight into `.untether-outbox/` (or another run's folder) are not sent with this run, because they may belong to another chat. They aren't dropped silently either: the run's skipped notice says how many there were (`📎 N files were written outside this run's folder (…/run-…/) and were not sent.`), without naming them, and the log has `outbox.outside_run_folder`.

If you set your own `[preamble] text`, each mention of your `outbox_dir` in it (`.untether-outbox` unless you changed it) is replaced with the run's folder. A run whose preamble doesn't name a folder — the preamble turned off, a custom text that doesn't mention the outbox, or a turn that skips the preamble such as a Codex plan turn — delivers the flat `.untether-outbox/` as before, without the isolation between runs; it never sends, zips or archives another run's `run-*` folder.

`outbox_stale_policy` mostly matters for those flat runs, because a run's own folder starts empty ([#1772](https://github.com/littlebearapps/untether/issues/1772)). Files already in `.untether-outbox/` when a flat run starts are moved once to `.untether-outbox/.skipped/` and listed in a `📎 N older files were already in …` notice (`"archive"`, the default; with `outbox_cleanup = false` they're listed but not moved), or sent with its answer (`"send"`). With `outbox_notify_skipped = false` that notice isn't sent. A file written less than 5 seconds before the run starts counts as the run's own and is sent. With `"archive"`, an older file from another run that is still going stays where it is. Flat runs share the one folder, though, so a file another run writes at about the same time (or, with `"send"`, at any time) can be sent with this run's answer. In every run the policy also decides what happens to files over `outbox_max_files`: `"archive"` moves them to the folder's `.skipped/` (unless `outbox_cleanup = false`), and `"send"` leaves them where they are.

When the run finishes successfully, Untether:

1. Scans the run's folder for files (flat scan, no subdirectories)
2. Keeps only the files written or copied into it **during this run** (#924) — judged by the later of the file's modification and status-change times, so `mv` and `cp -p` still count
3. Validates each file against deny globs, size limits, and path traversal rules
4. Sends valid files as Telegram documents with `📎 filename (size)` captions. Every file arrives as the original file, whatever its type: a `.webp` image is no longer turned into a sticker, so you can open it full-size and save it
5. Cleans up — deletes sent files and removes the run's folder once it's empty (and `.untether-outbox/` once no run folder is left)

Files are sent in alphabetical order, one at a time, immediately after the agent's text response. In a live Claude session, "this run" starts when the session started, so a background task's file that a later wake turn reports is still delivered.

!!! tip "Getting older files back"
    Files Untether moves aside (over the file count, for example) go to a `.skipped/` folder inside that run's folder; the notice names it, and `/file get <that path>` sends them as one zip. To have an agent re-send an older file, ask it to copy the file into the outbox again.

### Security

Outbox delivery reuses the same security rules as `/file get`:

- **Deny globs** — files matching `deny_globs` (by default `.git/**`, `.env` and `.env.*` files, `.envrc`, keys and certificates, `.ssh/**`, `.netrc`, `.npmrc`, `.pypirc`, cloud and database credentials) are surfaced to the user as a `📎 Outbox skipped` notice rather than silently dropped (#524)
- **Size limit** — files larger than 50 MB are skipped (and surfaced via the same notice)
- **Symlinks** — every symlink in the outbox is skipped (reported as `symlink`), wherever it points
- **Read once** — each file is read once through a descriptor that refuses links, pipes and anything over the size cap, so a file swapped after the scan is skipped (`changed after the scan`) rather than read; bidi and control characters in a file name show as `�` in the caption, document name and notice ([#1593](https://github.com/littlebearapps/untether/issues/1593))
- **Outbox location** — `outbox_dir` must be a relative path without `..`; an outbox that resolves outside the project (for example a symlinked `.untether-outbox`) is never scanned or archived (#924)
- **Empty files** — zero-byte files are skipped too
- **Older files** — files left in the outbox by earlier sessions (or by agents running outside Untether) are never attached to an unrelated answer (#924). They stay where they are; only a run without its own folder moves or sends them (`outbox_stale_policy`, above)
- **File count** — capped at `outbox_max_files` per delivery (default 10); extra files are listed in a notice and moved to the run folder's `.skipped/`; with `outbox_stale_policy = "send"` or `outbox_cleanup = false` they stay in the folder
- **One folder per run** — concurrent runs on one project (another chat, a topic, a cron or webhook) each deliver only their own folder ([#1594](https://github.com/littlebearapps/untether/issues/1594)). A failed run's folder is left in place (`/file get` it if you need the files) until it's a week old: when a run ends, run folders not modified for 7 days are removed, `.skipped/` archives included (only with `outbox_cleanup = true`)
- **Auto-cleanup** — sent files are deleted after delivery by default, preventing sensitive data accumulation. The run's folder stays while its session is open, so a background command can still write there. Files it leaves after the last answer are sent when the session closes, unless you closed it with `/cancel` or `/new` ([#1806](https://github.com/littlebearapps/untether/issues/1806))
- **Files Telegram doesn't take** — if Telegram refuses a file, or can't be reached, the file isn't deleted. The chat gets `📎 1 file couldn't be sent to Telegram:` with its name and where it is, also with `outbox_notify_skipped = false`. While the session is open, Untether tries again with each later answer and when the session closes. Otherwise fetch it with `/file get <path>`, or copy it from the host if the notice says it's too large for Telegram. If the run was in another project than the chat's own, put that project first: `/file get /<project> <path>`. With `outbox_cleanup = true`, a run folder nothing has changed in for 7 days is removed when a later run on the project ends. A folder sent as a zip isn't tried again: it moves to the run folder's `.skipped/`, the notice gives the path, and `/file get <path>` sends it as a zip ([#1836](https://github.com/littlebearapps/untether/issues/1836))
- **Failed/auto-continued runs** — actual file delivery is still gated on a successful run, but skipped items (directories, deny-globbed files, oversized files) are surfaced even when the run fails or auto-continues, so you always learn what the agent intended to send. Opt out via `outbox_notify_skipped = false`.

### Engine compatibility

All engines support outbox delivery — any agent that can write files to disk can use it.

| Engine | Works out of the box? | Notes |
|--------|-----------------------|-------|
| Claude Code | Yes | Best file generation capability |
| Codex CLI | Yes | — |
| OpenCode | Yes | — |
| Pi | Yes | — |
| Antigravity CLI | Yes | In **Ask me**, a write into the outbox asks for approval first ([Security](security.md#antigravity-ask-me)) |
| Gemini CLI (deprecated) | Yes | Untether runs it with `--approval-mode yolo` unless the chat picks **Edit files**, which can still write files |
| AMP (deprecated) | Yes | — |

!!! tip "Gemini CLI permissions (deprecated engine)"
    Untether runs Gemini CLI with `--approval-mode yolo` by default (the **Read-only** choice in `/config` → **Approval mode** lands on the same default), so it can create files for the outbox without any setup. See [Interactive approval → Gemini CLI](interactive-approval.md#gemini-cli-approval-mode).

### Limitations

- **Sub-directories need opt-in** — by default only files directly in the run's folder are sent; a subdirectory is archived to that folder's `.skipped/` and surfaced as `📎 Outbox skipped` (#524). Set `outbox_deliver_directories = "zip"` (#628) to bundle each one into a single `<name>.zip` document instead — recursive deny-globs, symlink pruning, and per-member/total/size caps apply.
- **Failed runs deliver no files** — the actual file send is still gated on a successful run, but the skipped-items notice fires either way so the user always learns what the agent intended to ship.
- **No real-time delivery** — files are sent after the run completes, not during.

<!-- TODO: capture screenshot of outbox delivery in Telegram -->

## Related

- [Commands & directives](../reference/commands-and-directives.md)
- [Config reference](../reference/config.md)
