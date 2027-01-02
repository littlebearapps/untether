# Plan mode

When you're away from the terminal, you need confidence that your agent won't go off-script. Plan mode controls how Claude Code handles permission requests through Untether: approve Claude's plan from your phone, have plans approved for you, hand decisions to Claude Code's classifier, or skip the plan phase and approve individual tools.

## Permission modes

| Mode | `/planmode` command | CLI flag | Behaviour |
|------|-------------------|----------|-----------|
| **Plan** | `/planmode on` | `--permission-mode plan` | Claude plans without editing files; you approve the plan (ExitPlanMode buttons) before changes start. Reads and searches don't raise buttons |
| **Plan-auto** | `/planmode plan-auto` | `--permission-mode plan` | Tools are auto-approved; ExitPlanMode is also auto-approved (no buttons) |
| **Auto** | `/planmode auto` | `--permission-mode auto` | Claude Code's own auto mode — a classifier approves routine work and blocks risky actions. No plan phase |
| **Accept edits** | `/planmode off` | `--permission-mode acceptEdits` | No plan phase; reads, file edits and common filesystem commands run without asking; other tools show Approve / Deny |

**Plan** puts one checkpoint before any change: Claude drafts a plan without editing files, and you approve it (or tap Pause & Outline Plan) before changes start. On recent Claude Code versions (2.1.285) plan mode no longer blocks a `Write` itself; since v0.36.2 such an edit shows Approve / Deny buttons in Plan, and is approved for you in Plan-auto ([#882](https://github.com/littlebearapps/untether/issues/882)).

**Plan-auto** keeps the plan phase but approves the plan-to-execution transition for you, so you don't tap a button for every ExitPlanMode. It approves only the plan that Claude wrote: if something else changed the plan file, [you're asked](#the-plan-in-the-final-message).

**Auto** hands the decision to Claude Code's own classifier rather than to Untether. Routine work — local edits, installing declared dependencies, read-only requests — runs without prompting, while risky actions are blocked: sending sensitive data to external endpoints, production deploys, force pushes, `rm -rf` on unresolvable targets. There's no plan phase at all. Questions the agent asks you still arrive as option buttons, and if the classifier blocks the same action repeatedly, Claude Code falls back to prompting you in Telegram.

**Accept edits** has no plan phase. Reads, file edits inside the project and common filesystem commands run without buttons; anything else (most shell commands, web fetches, MCP tools) shows Approve / Deny buttons unless your Claude Code `permissions.allow` rules already allow it. Before v0.36.0, Untether pre-approved `Bash`, `Read`, `Edit` and `Write` and approved everything else silently, so this mode never prompted ([#749](https://github.com/littlebearapps/untether/issues/749)). To keep the old hands-off behaviour, use **Plan-auto** or **Auto**, or add allow rules to your Claude Code settings. Of the four modes, this is the one that asks most often. Your own Claude Code `permissions.allow` rules still apply, so anything they allow runs without a button.

!!! note "Renamed in v0.36.0"
    **Plan-auto** was called **auto** before v0.36.0. Claude Code introduced its own `auto` mode, and the two names collided — Untether's version shadowed it, so the real one was unreachable. Per-chat settings you made through `/planmode` or `/config` are migrated for you the first time v0.36.0 starts. If you set `permission_mode = "auto"` in `untether.toml` and want the old behaviour, change it to `"plan-auto"`; Untether logs a warning at startup (and on a config reload that changes the list) naming every place it sees the ambiguous value.

    Auto mode needs a model (and gateway, if you use one) that supports it, and it must not be turned off in your Claude Code settings or by your organisation. When Claude Code can't honour auto, it quietly starts in its prompting `default` mode instead. Untether shows `⚠️ Asked for auto mode — Claude Code is running default (auto mode isn't available for this model); approvals will be requested` and sends each permission request to Telegram for approval rather than letting it through unchecked ([#751](https://github.com/littlebearapps/untether/issues/751)). Since v0.36.3 an auto chat pre-approves only `Read` from Untether's default allowlist, so Bash, Edit and Write ask in that case too; an `allowed_tools` you set yourself is still sent as written and pre-approves those tools ([#1577](https://github.com/littlebearapps/untether/issues/1577)).

## Setting the mode

Toggle per chat:

```
/planmode on         # plan mode: approve the plan before changes
/planmode plan-auto  # plan mode with auto-approved transitions
/planmode auto       # Claude Code's own classifier-gated auto mode
/planmode off        # no plan phase (acceptEdits); other tools ask
/planmode            # toggle: if currently on/plan-auto, turn off; otherwise turn on
/planmode show       # show current mode (with the CLI name, e.g. off (acceptEdits))
/planmode clear      # remove override, use engine config default
```

Mode is stored per chat and persists across sessions. New runs in the chat use the configured mode. The change applies from your next message; until then the current run and any background wake-ups keep the old mode, with one exception: a plan that is still being written in plan-auto is no longer approved for you once the chat is in a stricter mode. You get its card with buttons instead, and a line that says why ([#1874](https://github.com/littlebearapps/untether/issues/1874)). That counts from the moment your `/planmode` or `/config` tap reaches Untether, even if it isn't saved yet ([#1916](https://github.com/littlebearapps/untether/issues/1916)). A message sent while a run is working waits for that run, then starts in the new mode, even in a chat set to [steer](steer-follow-ups.md) or with an explicit `/steer` ([#1824](https://github.com/littlebearapps/untether/issues/1824)).

A message that is already waiting, behind a running turn or in a busy chat, never runs in a looser mode than the one it was sent in: send a prompt in plan mode, then `/planmode off`, and that prompt is still planned, while your next one isn't. Its card says *Runs in plan mode, the mode it was sent in*. A stricter mode does apply to waiting messages, and to a run that is still starting: held for memory, or sending its first card. A mode change sent just before the agent starts is waited for ([#1915](https://github.com/littlebearapps/untether/issues/1915)). If each of the two modes lets the agent do something without asking that the other doesn't (plan-auto and auto, for example, or Ask me and Workspace on Antigravity), the message runs in plan mode, and its card says that the mode was changed while it waited. This goes for Claude Code, Codex and Antigravity; the model, reasoning level and other settings are those at the time the run starts ([#1869](https://github.com/littlebearapps/untether/issues/1869)). To run a waiting message in the new mode, tap **cancel** on its card and send it again.

In a group, changing the mode needs a group admin or the creator, the same as the Permission mode page in `/config`; anyone else gets `changing settings is restricted to group admins.` and nothing changes. `/planmode show` is open to everyone. See [Admin-only commands](group-chat.md#admin-only-commands).

A mode that `/planmode` can't set (`default`/`manual`, `dontAsk`, `bypassPermissions`, set in `untether.toml` or by hand) is shown under its own name, never as `off`. With no override, `/planmode show` and `/config` say **engine default**: the chat uses `[engines.claude] permission_mode` from `untether.toml`, or Claude Code's own settings with no approval buttons if that's unset.

!!! warning "`dangerously_skip_permissions` overrides every mode"
    If `[engines.claude] dangerously_skip_permissions = true` is set in `untether.toml`, Untether passes `--dangerously-skip-permissions` and every mode runs with no permission checks, whatever `/planmode` or `/config` shows.

## "Pause & Outline Plan"

When Claude Code tries to exit plan mode (ExitPlanMode), you see three buttons instead of two:

- **✅ Approve Plan** — let Claude Code carry out the plan
- **❌ Deny** — block and ask Claude Code to explain
- **📋 Pause & Outline Plan** — require a written plan first (on its own row)

A message you send while this card is open waits for your answer, even in a chat set to steer ([#1822](https://github.com/littlebearapps/untether/issues/1822)): it runs after the turn ends, and in a plan chat it's planned with a card of its own.

In a plan chat the request also says what approving does: *Approving lets Claude carry out this plan. It still asks before some steps, such as writing outside the project. Plan mode resumes when this reply ends, or after the background agents it starts have finished.* In a chat where Claude Code switched to plan mode on its own, it says what your mode allows after that. With `/planmode off`, file edits in the project run without asking: *Approving lets Claude carry out this plan. It still asks before some steps, such as writing outside the project.* In the CLI's default (manual) mode: *Approving ends planning; Claude still asks before each action* ([#1878](https://github.com/littlebearapps/untether/issues/1878)). When you approve after an outline (below), the confirmation reads `✅ Plan approved — Claude will carry it out now · plan mode resumes when it's done` (the second half only when plan mode will come back, as in a plan chat).

<div markdown>

!!! untether "Untether"
    ▸ Claude needs your OK - tool: ExitPlanMode<br>
    Approving lets Claude carry out this plan. It still asks before some steps, such as writing outside the project. Plan mode resumes when this reply ends, or after the background agents it starts have finished.

<div class="tg-buttons">
<span class="tg-btn">✅ Approve Plan</span>
<span class="tg-btn">❌ Deny</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">📋 Pause &amp; Outline Plan</span>
</div>

</div>

<img src="../assets/screenshots/exit-planmode-buttons.jpg" alt="ExitPlanMode with Approve / Deny / Pause & Outline Plan buttons" width="360" loading="lazy" />

Tapping "Pause & Outline Plan" tells Claude Code to stop and write a comprehensive plan as a visible message in the chat. The plan must include:

1. Every file to be created or modified (full paths)
2. What changes will be made in each file
3. The order and phases of execution
4. Key decisions, trade-offs, and risks
5. The expected end result

This is useful when you want to review the approach before Claude Code starts making changes.

The outline card always shows the plan that is waiting for your answer, so Approve carries out what you read ([#1835](https://github.com/littlebearapps/untether/issues/1835)). If Claude comes back with a different plan after you approved one, you get a new card for it. There's no **Approve Plan** on a card that can't show the whole plan (Claude hasn't written it yet, or a part didn't reach Telegram): tap **Let's discuss** and ask for it again.

## Outline rendering

Outlines render as **formatted Telegram text** — headings, bold, code blocks, and lists display properly instead of raw markdown. This makes long outlines much easier to read on a phone.

For long outlines that span multiple messages, **Approve Plan / Let's discuss / Deny buttons appear on the last message** so you don't need to scroll back up to find them. After you act, the outline messages and their notification are **automatically deleted**, keeping the chat clean.

<img src="../assets/screenshots/post-outline-buttons.jpg" alt="Written outline with Approve Plan / Deny buttons on the last message" width="360" loading="lazy" />

<div markdown>

!!! untether "Untether"
    Here's my plan:

    1. **Read** `src/main.py` to understand current structure
    2. **Edit** `src/main.py` to refactor the `process()` function
    3. **Run** tests to verify no regressions

<div class="tg-buttons">
<span class="tg-btn">✅ Approve Plan</span>
<span class="tg-btn">❌ Deny</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">💬 Let's discuss</span>
</div>

</div>

- Tap **✅ Approve Plan** to let Claude Code proceed with implementation
- Tap **❌ Deny** to stop Claude Code and provide different direction
- Tap **💬 Let's discuss** to talk about the plan before deciding — Claude Code will ask what you'd like to change and wait for your reply

## The outline gate

After you tap "Pause & Outline Plan", Untether gates ExitPlanMode until it has a readable outline to show you:

- On current Claude Code CLIs the plan body arrives with the ExitPlanMode call itself, so the very next attempt is **held open** — the plan, long or short, is posted to the chat and Claude Code stays alive while you read it.
- If Claude Code retries **without** providing an outline (no plan body and no substantial chat text), the attempt is automatically denied once, with an instruction to write the plan. If the next attempt has no plan text either, you get a card that says so, with **Deny** and **Let's discuss** but no Approve.

Once there's a plan, **Approve Plan / Let's discuss / Deny buttons** appear in Telegram so you can act as soon as you've read it. This keeps the agent from bulldozing through when you've asked it to slow down and explain its approach, while still giving you a one-tap way to approve once you're satisfied.

*(Earlier versions also enforced a 30–120s escalating cooldown here — a workaround for a Claude Code v2.1.72-2.1.74 retry loop that was fixed upstream and retired in v0.35.4.)*

<div markdown>

!!! untether "Untether"
    ▸ Plan outlined — approve to proceed

<div class="tg-buttons">
<span class="tg-btn">✅ Approve Plan</span>
<span class="tg-btn">❌ Deny</span>
</div>
<div class="tg-buttons">
<span class="tg-btn">💬 Let's discuss</span>
</div>

</div>

## Auto-approval after plan approval

A plan approval covers the reply it was given in. Once you approve a plan, whether directly or with **Approve Plan** after an outline, the Edit, Write and Bash calls in the rest of that reply skip their per-tool diff previews. You have already reviewed the plan, so asking again for each tool would be redundant.

The approval ends with that reply. Claude Code keeps its process open after replying, so background jobs can report back and your next message goes straight in. Before v0.36.0 an approval carried on through every later message in that process, for up to four hours. Now:

- your next message, and any background wake-up, gets per-tool approvals again ([#383](https://github.com/littlebearapps/untether/issues/383));
- an **Approve Plan** tapped after an outline also covers your *next* message, so "outline → Approve Plan → go ahead" still needs only one tap. The second message after it asks again;
- **plan mode resumes when the reply ends.** Approving a plan takes Claude Code out of plan mode, and an open session used to stay out of it. Untether now switches it back when the reply ends, so your next message is planned again, and in a `plan` chat so is a background job's wake-up (a finished background task, a Monitor line, a scheduled wake-up): if it wants to act, you get a new plan to approve. In a `plan-auto` chat your messages are re-planned (and approved for you) but wake-ups aren't, since planning them would add cost and no check.

- **background agents the approved reply starts finish the job unplanned.** A background agent follows the session's mode, so switching back to plan mode under it would tell it to stop and plan halfway through the work you approved. Untether waits instead: plan mode comes back once those agents have finished (or have shown no activity for the background hold, `post_result_bg_max_hold`, 30 minutes by default). Anything that runs in the meantime, such as a message you send or another background job reporting back, is not re-planned, and its reply starts with *⚠️ Not re-planned: the approved plan's background agents are still running. Plan mode resumes when they finish.* Agents started by a later reply don't extend the wait.

One limit. A wake-up that starts the very moment the reply ends (or the moment the approved agents finish) can take its first step before plan mode is back; it is planned from its next step.

To turn the switch-back off, set `rearm_plan_mode = false` under `[watchdog]` in `untether.toml` (read at each new session). An approval then lasts until the session closes, as before v0.36.0.

## The plan in the final message

Untether deletes the plan messages once you tap a button. If Claude Code then finishes with only a short reply, Untether adds the plan to the top of the final message under **📋 Plan (approved):** so you still have it on your phone.

Only a plan you actually approved gets that header. That means you tapped Approve, `plan-auto` approved it for you, or you tapped Approve Plan after an outline. A plan you denied is never shown there, and neither is one that timed out. **Pause & Outline Plan** and **Let's discuss** don't reject the plan, so if you approve the same plan after the outline or the discussion, it is shown as usual.

Claude Code keeps the plan in a plan file and also sends a copy with its plan request. When it writes the file and asks for approval in the same step, that copy can still hold the *previous* plan. Untether takes the plan from the file instead, so the plan under the header is the one you approved. If Claude Code doesn't use a plan file and the copy matches a plan you denied, Untether leaves the plan out rather than label the denied text as approved ([#793](https://github.com/littlebearapps/untether/issues/793)).

If something other than Claude changes the plan file (you, a sync tool, or a hook that formats files), Approve doesn't carry the change out unseen: the plan goes back to Claude, and the next card shows the whole plan as it is now. That applies from the moment Claude has written the plan, not only while a card waits. After a session was closed, the first card for an older plan shows it in full as well. If a formatter hook changes every plan, you see that longer card each time Claude writes one ([#1913](https://github.com/littlebearapps/untether/issues/1913)).

In a `plan-auto` chat such a plan isn't approved for you either. It goes back to Claude once, the chat says *Plan sent back: something else changed the plan file*, and the next plan comes as a card with buttons. Once you've approved one, or sent a new message after seeing it, plans are approved for you again; after **Deny**, the next plan gets a card too ([#1978](https://github.com/littlebearapps/untether/issues/1978)). A cron or webhook run has nobody to ask, so there the plan is denied and the run ends with the reason. If a formatter hook changes every plan, those runs are denied every time: leave the plans folder out of the hook, or use another mode for them ([#1961](https://github.com/littlebearapps/untether/issues/1961)).

Untether also remembers how Claude left each plan. In a `plan-auto` chat, an older plan that changed while its session was closed, or that Untether doesn't know, comes as a card that shows it in full ([#1979](https://github.com/littlebearapps/untether/issues/1979)). In `plan` chats the first card for an older plan always shows it in full.

## Per-cron override (scheduled runs) {#cron-override}

When a scheduled cron fires into a plan-mode chat, the default behaviour is to inherit the chat's plan mode — which means the cron run pauses for an approval nobody's awake to give. Set `permission_mode` on the cron itself to override just that run:

```toml
[[triggers.crons]]
id = "daily-summary"
schedule = "0 8 * * *"
chat_id = -1001234567890
engine = "claude"
prompt = "Post yesterday's key events."
permission_mode = "auto"        # or "plan-auto"
```

For unattended crons, `auto` is usually the better choice: Claude Code's classifier judges each action on its own terms and blocks risky ones, whereas `plan-auto` waves through the plan gate and then lets the rest of the run proceed unchecked. Use `plan-auto` when you specifically want the plan phase — for example so the plan itself gets posted to the chat for you to read later.

!!! warning "`auto` changed meaning in v0.36.0"
    Before v0.36.0, `permission_mode = "auto"` on a cron meant plan mode with the plan gate auto-approved. It now selects Claude Code's own auto mode. Existing crons keep working but behave differently — set `"plan-auto"` to restore the previous behaviour. Untether logs one warning at startup, and again if a config reload changes the list, naming every engine setting and cron that uses `"auto"`. It also logs a warning (`trigger.unattended_approval_risk`) at startup for crons set to `default`, `manual`, `acceptEdits` or `plan`, and when a cron or webhook fires into a chat whose mode will ask for approval. Since v0.36.0 nothing waits: an unattended run denies anything it would have asked about and lists the denials in its final ([#835](https://github.com/littlebearapps/untether/issues/835)), so set an explicit `permission_mode` (`plan-auto`, `auto` or `bypassPermissions`) on every Claude cron that should act on its own.

Precedence: cron `permission_mode` > per-chat `/planmode` > engine config default. The rest of the chat's interactive traffic continues to honour plan mode. See [Schedule tasks — Autonomous crons](schedule-tasks.md#autonomous-crons) for the full reference.

## Antigravity CLI: Plan first

Antigravity has its own plan mode, **Plan first** ([#981](https://github.com/littlebearapps/untether/issues/981)). In an Antigravity chat `/planmode on` turns it on, `/planmode off` goes back to Workspace, `/planmode show` names the current mode and a bare `/planmode` toggles; `plan-auto` and `auto` aren't offered for Antigravity. It needs no plugin on the host, and works differently from Claude's plan mode:

- Antigravity plans in one run and **stops**: the final shows the plan, followed by a card with **✅ Approve Plan**, **❌ Deny** and **💬 Let's discuss**. Nothing in the project changes until you approve.
- **Approve Plan** starts a second run in the same conversation, in Workspace mode (file edits, no shell). Its answer starts `📋 Plan (approved)`.
- **Deny** and **Let's discuss** run nothing; reply to revise the plan and a new card appears.
- There is no Pause & Outline button: the plan file already is the outline.
- Cron and webhook runs post the plan and change nothing; set `permission_mode = "workspace"` on a cron that should make the change.

Details: [Interactive approval — Antigravity: Plan first](interactive-approval.md#antigravity-plan-first).

## Codex CLI: Plan first

Codex has plan mode on the app-server transport only (`transport = "app-server"` under `[engines.codex]`,
[#965](https://github.com/littlebearapps/untether/issues/965)). In a Codex chat `/planmode on` (or `/config` →
Approval policy → **Plan first**) turns it on, `/planmode plan-auto` approves plans for you, `/planmode off` goes back
to the chat's usual policy, `/planmode show` names the current mode and a bare `/planmode` toggles. On exec,
`/planmode` says plan mode needs the app-server transport.

- Codex plans in its own Plan mode, read-only, asking before anything more than reading. The final is the plan,
  followed by a card with **✅ Approve Plan**, **❌ Deny** and **💬 Keep planning**.
- **Approve Plan** starts a run on the same thread in **Ask me** mode. Its answer starts `📋 Plan (approved)`.
- After a switch to **Safe** or **Ask before writes**, an open card can't be approved any more: the tap is refused, and
  the card says why ([#1962](https://github.com/littlebearapps/untether/issues/1962)). A plan you approved before the switch is still carried out.
- **Deny** and **Keep planning** run nothing; reply to revise the plan and a new card replaces the old one.
- `/cancel` right after the approval, before Codex has started on the plan, withdraws it: *cancelled the approved plan
  before it started* ([#1881](https://github.com/littlebearapps/untether/issues/1881)). The same goes for Antigravity's plans.
- **plan-auto** posts the card already approved and Codex starts on the plan with no tap. That goes by the chat's mode at
  that moment: after a switch to **Plan first** you get the usual buttons, and in **Safe** or **Ask before writes**
  nothing is carried out. A message you send before Codex has started on the plan comes first too: the approval is taken
  back, and the card gets its buttons again and says so, or, in the last seconds before the start, the run says that
  nothing was carried out. Once your message's run has begun, the plan is over, also if you then `/cancel` that run: the
  card closes ([#1925](https://github.com/littlebearapps/untether/issues/1925)). If you switch in the few seconds before Codex
  starts on the plan, a message says that nothing was carried out; send one to go on ([#1874](https://github.com/littlebearapps/untether/issues/1874)).
- Questions Codex asks while planning come as option buttons; see
  [Answering questions](interactive-approval.md#answering-questions).
- Cron and webhook runs post the plan and change nothing; set `permission_mode = "auto"` on a cron that should make
  the change.
- After switching a chat that used Plan first to the exec transport, send `/new`.

Details: [Interactive approval — Codex: Plan first](interactive-approval.md#codex-plan-first).

## Related

- [Interactive approval](interactive-approval.md) — how approval buttons and diff previews work
- [Schedule tasks](schedule-tasks.md#autonomous-crons) — per-cron permission override
- [Configuration](../reference/config.md) — setting default permission mode in `untether.toml`
