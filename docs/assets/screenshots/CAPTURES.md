# Screenshot Capture Checklist

Filenames, descriptions, and capture notes for each screenshot. All images go in
`docs/assets/screenshots/`. Crop tightly to the relevant UI element — no status
bars, no keyboard, no notification tray.

**Bot:** the dev instance's bot (never a production chat)
**Theme:** Light Telegram theme
**Content:** Real tasks against the Untether repo (public, nothing sensitive)

## Tier 0: README (3 images)

- [x] `hero-voice-to-result.jpg` — Voice waveform bubble → progress streaming (3-4 actions) → final result with footer. Crop to chat area only. *This single image tells the entire story.*
- [x] `approval-diff-preview.jpg` — Edit tool showing `- old` / `+ new` lines with Approve/Deny/Pause buttons. Crop to approval message + buttons.
- [ ] `plan-outline-approve.jpg` — Outline text + Approve Plan / Deny buttons. Crop to outline + buttons. **RECAPTURE (post-#383): `✅ Approve Plan` label + caption ([#783](https://github.com/littlebearapps/untether/issues/783)).**

## Tier 1: Website extras (4 images)

- [x] `browse-directory.jpg` — `/browse` inline keyboard with directory listing (use untether's own repo).
- [x] `usage-command.jpg` — `/usage` cost tracking output.
- [x] `multi-engine-switch.jpg` — Engine switching: `/claude` then `/codex` in same chat.
- [ ] `verbose-vs-compact.jpg` — Side-by-side or sequential compact vs verbose for same action.

## Tier 2: Tutorial screenshots (12 images)

- [x] `progress-streaming.jpg` — Progress message showing "working · codex · 12s" with action list.
- [ ] `final-answer-footer.jpg` — Final answer with model/cost footer and resume line. **RECAPTURE: resume line now below cost/subscription footer.**
- [x] `cancel-button.jpg` — Cancel button on progress and the resulting "cancelled" status.
- [x] `deny-response.jpg` — Claude acknowledging a denial and explaining intent.
- [x] `plan-outline-text.jpg` — Claude's written outline/plan as visible text in chat.
- [ ] `post-outline-buttons.jpg` — Post-outline Approve Plan / Deny buttons. **RECAPTURE (post-#383): `✅ Approve Plan` / `❌ Deny` / `💬 Let's discuss` + caption ([#783](https://github.com/littlebearapps/untether/issues/783)).**
- [x] `ask-question-options.jpg` — AskUserQuestion with option buttons.
- [x] `ask-reply-continue.jpg` — User replying with text to AskUserQuestion, Claude continuing.
- [x] `chat-auto-resume.jpg` — Follow-up message auto-resuming without reply.
- [x] `stateless-reply-resume.jpg` — Stateless mode with user replying to a message with resume line.
- [ ] `botfather-newbot.jpg` — BotFather /newbot flow. **REDACT the bot token.**
- [ ] `onboarding-wizard.jpg` — Terminal showing the workflow selection step.

## Tier 3: How-to screenshots (16 images)

- [x] `approval-buttons-howto.jpg` — Approval message with Approve/Deny/Pause inline buttons + tool summary.
- [ ] `approval-diff-howto.jpg` — Diff preview on approval (Edit with `- old` / `+ new` lines).
- [x] `ask-text-reply-howto.jpg` — AskUserQuestion with option buttons and "Other (type reply)".
- [ ] `exit-planmode-buttons.jpg` — ExitPlanMode with Approve/Deny/Pause buttons. **RECAPTURE (post-#383): `✅ Approve Plan` label + approval caption ([#783](https://github.com/littlebearapps/untether/issues/783)).**
- [ ] `outline-approve-buttons.jpg` — Written outline + Approve Plan / Deny buttons below.
- [x] `cost-warning-alert.jpg` — Cost warning alert showing budget threshold exceeded.
- [x] `voice-transcription.jpg` — Voice note followed by transcribed text and agent output. (iPhone)
- [x] `voice-dictation-tap.jpg` — Telegram's transcription box while recording, with the words to tap, for `how-to/voice-notes.md` ([#1892](https://github.com/littlebearapps/untether/issues/1892)). (iPhone)
- [x] `file-put.jpg` — Document upload with `/file put` caption and saved confirmation. (iPhone)
- [x] `file-get.jpg` — `/file get` response with fetched file as document. (iPhone)
- [ ] `session-auto-resume.jpg` — Chat session auto-resume. (iPhone)
- [ ] `forum-topic-context.jpg` — Forum topic bound to project/branch with context footer. (MacBook)
- [ ] `config-menu.jpg` — `/config` home page with inline keyboard buttons. (MacBook) **RECAPTURE: now includes help/bug links in footer.**
- [ ] `verbose-vs-compact.jpg` — Side-by-side or sequential compact vs verbose for same action. (MacBook)
- [ ] `webhook-notification.jpg` — Webhook-triggered run with rendered prompt and progress. (MacBook)
- [ ] `scheduled-message.jpg` — Telegram scheduled message picker for a task. (iPhone)

## Tier 4: Supporting screenshots (12 images)

- [ ] `planmode-on.jpg` — `/planmode on` confirmation. (iPhone) **RECAPTURE (post-#747): the reply now reads "permission mode on for this chat: …" ([#783](https://github.com/littlebearapps/untether/issues/783)).**
- [ ] `planmode-auto.jpg` — `/planmode plan-auto` confirmation (the current file still shows the old `/planmode auto` reply). (iPhone) **RECAPTURE (post-#747) as `planmode-plan-auto.jpg`: `/planmode plan-auto` confirmation, for the #741 rename ([#783](https://github.com/littlebearapps/untether/issues/783)).**
- [ ] `planmode-show.jpg` — `/planmode show` output. (iPhone) **RECAPTURE (post-#747): `/planmode show` with the mode set to `plan-auto` ([#783](https://github.com/littlebearapps/untether/issues/783)).**
- [x] `project-command.jpg` — `/<project>` command with ctx: footer. (iPhone)
- [ ] `branch-directive.jpg` — `@branch` directive response with ctx: project @branch footer. (iPhone)
- [x] `agent-resolution.jpg` — `/agent` command output showing engine resolution layers. (MacBook) **RECAPTURE (v0.36.1): the `available:` line now includes `antigravity` (the current file lists the old six engines).**
- [x] `engine-footer.jpg` — Engine directive in progress footer (e.g. /codex). (iPhone)
- [ ] `route-by-chat.jpg` — Chat bound to project, message routed with project context in footer. (iPhone)
- [ ] `startup-message.jpg` — Bot startup message showing version and engine info. **RECAPTURE: now includes help/bug links on separate line.**
- [ ] `project-init.jpg` — Terminal `untether init` showing project registration.
- [ ] `doctor-output.jpg` — `untether doctor` output with check results.
- [ ] `doctor-all-passing.jpg` — `untether doctor` with all checks passing.
- [ ] `journalctl-startup.jpg` — journalctl output showing untether-dev starting cleanly.
- [ ] `worktree-run.jpg` — Worktree run with @branch directive and project context in footer.

## Tier 5: v0.35.0 features (7 images)

- [ ] `config-menu-v035.jpg` — `/config` home page with 2-column toggle layout and help/bug links footer (replaces old `config-menu.jpg` when captured).
- [ ] `outline-formatted.jpg` — Formatted plan outline with headings/bold/code blocks in Telegram.
- [ ] `outline-buttons-bottom.jpg` — Approve/Deny buttons on the last chunk of a multi-message outline.
- [x] `outbox-delivery.jpg` — Agent-sent files appearing as Telegram documents with `📎` captions.
- [ ] `orphan-cleanup.jpg` — Progress message showing "⚠️ interrupted by restart" after orphan cleanup.
- [ ] `continue-command.jpg` — `/continue` picking up a CLI session from Telegram.
- [ ] `config-cost-budget.jpg` — Cost & Usage sub-page with budget and auto-cancel toggles.

## Tier 6: v0.36.1 Antigravity CLI (17 images)

This is the single list of Antigravity screenshots still to capture. Each one has a
`<!-- TODO: capture screenshot: antigravity-… -->` placeholder in the page named after it; replace the
placeholder with the `<img>` tag when the file lands ([#1178](https://github.com/littlebearapps/untether/issues/1178)).

Capture these in an Antigravity chat bound to a test project, with Untether's agy plugin installed on the host
unless the entry says otherwise. Crop out home-folder paths, conversation ids you don't want public, and any
account email in `/usage` or `/stats auth`.

- [ ] `antigravity-config-home.jpg` — `/config` home page in an Antigravity chat, showing Permission mode and Effort. (`how-to/antigravity.md`)
- [ ] `antigravity-workspace-final.jpg` — Final message of a Workspace run with the model · effort · workspace footer and the `agy --conversation …` resume line. (`how-to/antigravity.md`)
- [ ] `antigravity-background-block.jpg` — A Full access run's progress message with the `⏳ background (N)` block listing a 🐚 command and a 🤖 subagent row with elapsed times. (`how-to/antigravity.md`)
- [ ] `antigravity-permission-mode.jpg` — `/config` → Permission mode on a host **without** the plugin: Workspace / Full access / 🔒 Ask me — set up / Plan first, the 🔐 Telegram approvals button and the "send /new" warning line. (`how-to/antigravity.md`)
- [ ] `antigravity-full-access-toast.jpg` — The toast after picking Full access: "Permission mode: full access — send /new if you're switching from Workspace or Plan first (not from Ask me)". (`how-to/antigravity.md`)
- [ ] `antigravity-ask-me-card.jpg` — An Ask me approval card for `$ git status` with ✅ Approve / ❌ Deny / ✅ Always allow this command here. (`how-to/antigravity.md`)
- [ ] `antigravity-blocked-outside-project.jpg` — A Workspace run with a "⚠️ Blocked: protected file or one outside the project" row and the blocked notice at the end of the reply. (`how-to/antigravity.md`)
- [ ] `antigravity-question-card.jpg` — An Antigravity `ask_question` card with option buttons and Other (type reply), with the progress row above it. (`how-to/antigravity.md`)
- [ ] `antigravity-agy-gate-status.jpg` — Terminal output of `untether agy-gate status --project <folder>` with the plugin installed and loaded (crop the home-folder path). (`how-to/antigravity.md`)
- [ ] `antigravity-effort-limited.jpg` — `/config` → Effort in a chat whose model is set without an effort suffix, showing only the levels that model accepts. (`how-to/antigravity.md`)
- [ ] `antigravity-usage-quota.jpg` — `/usage` showing the quota groups with bars and reset times, the `AI credits: … remaining` line, then the last session's tokens. (`how-to/antigravity.md`)
- [ ] `antigravity-plan-first-card.jpg` — End of a Plan first answer (`📋 Plan — implementation_plan.md` and plan text) followed by the ✅ Approve Plan / ❌ Deny / 💬 Let's discuss card. (`how-to/interactive-approval.md`, `tutorials/interactive-control.md`)
- [ ] `antigravity-telegram-approvals-page.jpg` — `/config` → 🔐 Telegram approvals with the plugin installed: Plugin, "Approval and question wait: 900 s", "This chat's project: ready (agy lists the hooks)", the three `untether agy-gate` commands and the 🔄 Re-check / ← Back buttons. (`how-to/inline-settings.md`)
- [ ] `antigravity-ask-me-refused.jpg` — The plain reply in an Ask me chat on a host **without** the plugin: "Ask me needs Telegram approvals, which aren't set up on this host. Run untether agy-gate install on the host …", ending "Nothing was run. Workspace and Full access still work here." (`how-to/troubleshooting.md`)
- [ ] `antigravity-steer-received.jpg` — Follow-up set to steer: a message sent mid-run answered "↪️ Steered into the current run.", and the progress message showing the `↪️ steer received: …` row. (`how-to/steer-follow-ups.md`)
- [ ] `antigravity-engine-switch.jpg` — `/agent set antigravity` answered "chat default engine set to antigravity", then the next message's `working · antigravity` progress message. (`how-to/switch-engines.md`)
- [ ] `antigravity-quota-footer.jpg` — The end of a final answer with Subscription usage on: the footer and the `⚡ Gemini Models 5h: 12% | wk: 3%` quota line. (`how-to/subscription-usage.md`)

## Reuse map

Some screenshots appear in multiple doc pages. The filename column shows which
file to use; docs reference the same image via relative paths.

| Screenshot | Used in | Notes |
|-----------|---------|-------|
| `approval-diff-preview.jpg` | README, tutorials/interactive-control | Docs use this name, not `approval-diff-howto` |
| `plan-outline-approve.jpg` | README, tutorials/interactive-control | |
| `chat-auto-resume.jpg` | tutorials/conversation-modes, how-to/chat-sessions | Docs use this name, not `session-auto-resume` |
| `post-outline-buttons.jpg` | tutorials/interactive-control, how-to/interactive-approval | Docs use this name, not `outline-approve-buttons` |
| `project-command.jpg` | how-to/projects, how-to/route-by-chat | Docs use this name, not `route-by-chat` |
| `verbose-progress.jpg` | how-to/verbose-progress | Docs use this name, not `verbose-vs-compact` |
| `browse-directory.jpg` | how-to/browse-files (Tier 1 and Tier 3 share) | |
| `usage-command.jpg` | how-to/cost-budgets (Tier 1 and Tier 3 share) | |
| `antigravity-plan-first-card.jpg` | how-to/interactive-approval, tutorials/interactive-control | |
| `antigravity-ask-me-card.jpg` | how-to/antigravity, tutorials/interactive-control | |

## Retired

- `cooldown-auto-deny.jpg` — removed in v0.36.0 ([#783](https://github.com/littlebearapps/untether/issues/783)); the progressive cooldown it illustrated was retired in v0.35.4 ([#570](https://github.com/littlebearapps/untether/issues/570)), and the file was a byte-for-byte copy of `post-outline-buttons.jpg`. Don't recapture.
