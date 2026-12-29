"""Codex app-server approval cards (#963).

Codex asks with three server requests (``item/commandExecution|fileChange|
permissions/requestApproval``); the runner defers each (``codex_rpc.DEFER``),
this module turns it into a Telegram card and maps each button to Codex's own
decision, and :class:`CodexResponder` writes the answer from the callback
task. Everything shown is Codex's data; only the rendering is Untether's.

Button → decision (plan §5.4, D2, D3; P-A on 0.171.0: an unlisted
``decline`` is accepted and the turn carries on):

========================  ==================  ==============  =================
button (``ia:`` action)   command             file change     permissions
========================  ==================  ==============  =================
✅ Approve (approve)      accept              accept          grant, turn
🔁 Allow for session      acceptForSession    acceptForSess.  grant, session
📌 Always allow (always)  amendment object    —               —
❌ Deny (deny)            decline             decline         grant nothing
🛑 Stop (stop)            cancel              cancel          —
========================  ==================  ==============  =================
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import arrival_mode
from ..background_status import escape_markdown
from ..interactive.preview import (
    EMPTIES_NOTE,
    diff_empties_file,
    format_command_preview,
    format_diff_preview,
    format_unified_diff_preview,
    plain_reason,
    reason_line,
)
from ..interactive.questions import _ASK_QUESTION_FLOWS
from ..interactive.registry import (
    _REQUEST_TO_CHANNEL,
    _REQUEST_TO_INPUT,
    _REQUEST_TO_THREAD,
    Decision,
    request_stopping,
)
from ..logging import get_logger
from ..markdown import inline_code, utf16_len, visible_controls
from ..schemas import codex_app_server as cas
from ..utils.error_display import (
    redact_error_secrets,
    redact_marked_up_secrets,
    redact_url_secrets,
)
from ..utils.paths import get_run_base_dir, relativize_path
from .codex_rpc import CodexRpcClosed, CodexRpcPeer, CodexRpcWriteTimeout

logger = get_logger(__name__)

ENGINE = "codex"
CALLBACK_PREFIX = "ia"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_APPROVAL = "item/fileChange/requestApproval"
PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
APPROVAL_METHODS = frozenset({COMMAND_APPROVAL, FILE_APPROVAL, PERMISSIONS_APPROVAL})
# #965: Plan mode questions, answered from the shared ask keyboard.
USER_INPUT = "item/tool/requestUserInput"
# #1850: the ``agentMessage`` its async question tool sends; Codex takes the
# answer only as a user message, so it goes back as a ``turn/steer``.
ASYNC_QUESTION = "request_user_input_async"
QUESTIONS = frozenset({USER_INPUT, ASYNC_QUESTION})
MAX_QUESTIONS = 3
MAX_OPTIONS = 4
QUESTION_ANSWERED = "❓ answered"
QUESTION_ANSWERED_SECRET = "❓ answered (hidden)"
QUESTION_WITHDRAWN = "❓ question withdrawn — Codex stopped waiting"
QUESTION_CANCELLED = "❓ question cancelled"  # #1689: the user's /cancel or /new
# #1850: the turn didn't wait (its final then repeats the question) or stopped.
QUESTION_LEFT_OPEN = "❓ no answer before the turn ended"
_PREFIX_MAX = 40
_WHY_UNKNOWN = (
    "Codex didn't say. It asks when something needs more than its sandbox allows."
)

# Closing row per answer (the card's title after the tap).
ANSWER_TITLES: dict[str, str] = {
    "approve": "✅ Approved",
    "session": "🔁 Allowed for session",
    "always": "📌 Always allowed",
    "deny": "❌ Denied",
    "stop": "🛑 Stopped",
}
_KIND_NAMES = {
    COMMAND_APPROVAL: "command",
    FILE_APPROVAL: "file change",
    PERMISSIONS_APPROVAL: "permissions",
    USER_INPUT: "question",
}


@dataclass(slots=True)
class Card:
    title: str
    # Short label for the closing row ("curl -sI https://…").
    label: str
    # ia action -> the JSON-RPC result Codex gets for it.
    decisions: dict[str, Any]
    buttons: list[list[dict[str, str]]]


@dataclass(slots=True)
class Pending:
    rpc_id: int | str
    method: str
    action_id: str
    label: str
    decisions: dict[str, Any]
    answer: str | None = None
    # #964 §16 item 5: the main turn the card belongs to.
    turn_id: str | None = None
    # #965 questions: flow question text -> Codex's question id, and whether
    # any question is ``isSecret`` (D5). Never holds an answer.
    ids: dict[str, str] = field(default_factory=dict)
    secret: bool = False
    # #1850, async questions: the id the card's answer is steered with, those of
    # every steer that can be the answer (the card's, each ``/steer``), and the
    # one Codex read.
    answer_uuid: str = ""
    steer_uuids: set[str] = field(default_factory=set)
    read_uuid: str | None = None


@dataclass(slots=True)
class CodexApprovals:
    """One run's open cards, keyed by Untether's request id."""

    session_key: str
    peer: CodexRpcPeer
    pending: dict[str, Pending] = field(default_factory=dict)
    by_rpc: dict[int | str, str] = field(default_factory=dict)


# session_key ("codex:<thread id>") -> the run's approvals (Antigravity's
# ``_RUNS`` pattern); removed with ``registry.drop_session`` at run end.
_RUNS: dict[str, CodexApprovals] = {}


def kind_name(method: str) -> str:
    return _KIND_NAMES.get(method, method)


def new_request_id() -> str:
    # ``ia:session:cx_<12 hex>`` stays far under Telegram's 64-byte limit.
    return f"cx_{secrets.token_hex(6)}"


def _command_actions(params: cas.CommandApprovalParams) -> str:
    """Codex's parsed summary (``commandActions``): an extra line only, never
    a stand-in for the command that actually runs."""
    actions = [
        a.get("command")
        for a in params.command_actions or ()
        if isinstance(a, dict) and isinstance(a.get("command"), str)
    ]
    return "; ".join(actions)


def _short(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _code(text: str, limit: int = 60) -> str:
    """A value from Codex on a card (command, host, path, tool, kind) as a
    code span its own backticks or markdown can't break out of."""
    return inline_code(_short(text, limit)) or '""'


def _command_decisions(params: cas.CommandApprovalParams) -> list[Any]:
    """Codex's decision list: ``availableDecisions`` when the server sends it
    (an experimental field it sends on stable connections, findings H2),
    else Codex's own ``default_available_decisions`` (approvals.rs L379)."""
    if params.available_decisions:
        return list(params.available_decisions)
    if params.network_approval_context is not None:
        listed: list[Any] = ["accept", "acceptForSession"]
        allow = next(
            (
                a
                for a in params.proposed_network_policy_amendments or ()
                if isinstance(a, dict) and a.get("action") == "allow"
            ),
            None,
        )
        if allow is not None:
            listed.append(
                {"applyNetworkPolicyAmendment": {"network_policy_amendment": allow}}
            )
        return [*listed, "cancel"]
    listed = ["accept"]
    if params.proposed_execpolicy_amendment:
        listed.append(
            {
                "acceptWithExecpolicyAmendment": {
                    "execpolicy_amendment": params.proposed_execpolicy_amendment
                }
            }
        )
    return [*listed, "cancel"]


def _always_rule(decision: dict[str, Any]) -> str | None:
    """What an object decision saves (a command prefix or a host), or None for
    one Untether doesn't know (skipped, never rendered)."""
    if "acceptWithExecpolicyAmendment" in decision:
        inner = decision["acceptWithExecpolicyAmendment"]
        prefix = inner.get("execpolicy_amendment") if isinstance(inner, dict) else None
        if not isinstance(prefix, list) or not prefix:
            return None
        text = " ".join(str(p) for p in prefix)
        if "\n" in text:
            return None  # the TUI never offers a multi-line prefix either
        return redact_url_secrets(text)
    if "applyNetworkPolicyAmendment" in decision:
        inner = decision["applyNetworkPolicyAmendment"]
        rule = (
            inner.get("network_policy_amendment") if isinstance(inner, dict) else None
        )
        if not isinstance(rule, dict) or rule.get("action") != "allow":
            return None
        host = rule.get("host")
        if not isinstance(host, str) or not host:
            return None
        return host
    return None


def _keyboard(
    request_id: str, decisions: dict[str, Any], labels: dict[str, str]
) -> list[list[dict[str, str]]]:
    # Built before the request is registered, so the prefix is spelled out
    # (approval_keyboard would read it from the registry).
    rows = [
        [
            {"text": text, "callback_data": f"{CALLBACK_PREFIX}:{action}:{request_id}"}
            for action, text in (("approve", "✅ Approve"), ("deny", "❌ Deny"))
            if action in decisions
        ]
    ]
    for action, default in (
        ("session", "🔁 Allow for session"),
        ("always", ""),
        ("stop", "🛑 Stop"),
    ):
        if action in decisions:
            rows.append(
                [
                    {
                        "text": labels.get(action, default),
                        "callback_data": f"{CALLBACK_PREFIX}:{action}:{request_id}",
                    }
                ]
            )
    return rows


# #1823: what the file list may take of a card.
_FILES_UNITS = 2600


def _file_change_lines(changes: list[Any], *, diff: bool) -> tuple[list[str], int]:
    """(card lines, files that aren't on the card). Too long with the diffs:
    every path without them, deletions and paths outside the project first
    (#1823). A card with files left out must not offer to approve them."""
    # (shown first when space is short, the path's line, the full entry)
    entries: list[tuple[bool, str, str]] = []
    hidden = 0
    for change in changes:
        if not isinstance(change, dict):
            hidden += 1
            continue
        path = str(change.get("path") or "")
        kind = change.get("kind") if isinstance(change.get("kind"), dict) else {}
        kind_type = kind.get("type")
        text = str(change.get("diff") or "")
        relative = relativize_path(path)
        first = kind_type == "delete" or _outside(relative)
        line = f"📝 {_code(relative, 4000)}"
        preview = ""
        empties = False
        if kind_type == "delete":
            line = f"🗑 {_code(relative, 4000)}"
        elif kind_type == "add":
            preview = format_diff_preview(
                "Write", {"file_path": path, "content": redact_url_secrets(text)}
            )
            line += " (new)"
            empties = not text.strip() and os.path.exists(path)
        else:
            move = kind.get("move_path")
            if isinstance(move, str) and move:
                target = relativize_path(move)
                first = first or _outside(target)
                line += f" → {_code(target, 4000)}"
                path = ""  # #1819: the line above names both files
                # Codex ends a move's diff with this (0.179.0).
                text = text.rstrip().removesuffix(f"Moved to: {move}")
            empties = diff_empties_file(
                text, _in_project(str(change.get("path") or ""))
            )
            preview = format_unified_diff_preview(path, redact_url_secrets(text))
            if preview and not path:
                preview = f"{line}\n{preview}"
        note = f"\n{EMPTIES_NOTE}" if empties else ""  # #1932: also without diffs
        full_entry = ((diff and preview) or line) + note
        entries.append((first or empties, line + note, full_entry))
    full = [entry for _, _, entry in entries]
    if utf16_len("\n".join(full)) <= _FILES_UNITS:
        return full, hidden
    lines = ["Too many changes to show here, so this lists the files only:"]
    left = _FILES_UNITS - utf16_len(lines[0])
    for n, (_, line, _) in enumerate(sorted(entries, key=lambda e: not e[0])):
        left -= utf16_len(line) + 3
        if left < 0:
            hidden += len(entries) - n
            break
        lines.append(line)
    return lines, hidden


def _in_project(path: str) -> str:
    """The real file at *path* if it's in the run's folder, else "": nothing
    else is read before the approval."""
    base = os.path.realpath(get_run_base_dir() or Path.cwd())
    real = os.path.realpath(os.path.join(base, path))
    return real if real.startswith(os.path.join(base, "")) else ""


def _outside(relative: str) -> bool:
    return os.path.isabs(relative) or relative.startswith("..")


def _session_label(changes: list[Any]) -> tuple[str, str] | None:
    """#1763: (button text, card line) for "Allow for session" on a file card.
    Codex remembers it for each path in the change, in its process (0.179.0
    ``ApplyPatchApprovalKey``). None when the files aren't known."""
    paths: set[str] = set()
    for change in changes:
        if isinstance(change, dict):
            kind = change.get("kind")
            moved = kind.get("move_path") if isinstance(kind, dict) else None
            paths |= {p for p in (change.get("path"), moved) if isinstance(p, str)}
    paths.discard("")
    if not paths:
        return None
    if len(paths) == 1:
        name = _short(redact_url_secrets(Path(paths.pop()).name), _PREFIX_MAX)
        files = "this file"
    else:
        name, files = f"{len(paths)} files", "these files"
    return (
        f"🔁 Allow for session: {name}",
        f"🔁 also lets later edits to {files} through without asking, "
        "until the Codex session closes.",
    )


def _entry_text(entry: Any) -> str | None:
    """One ``FileSystemSandboxEntry`` as a line, or None when Untether can't
    show it (then it isn't granted either)."""
    if not isinstance(entry, dict) or entry.get("access") not in {
        "read",
        "write",
        "deny",
    }:
        return None
    path = entry.get("path")
    if not isinstance(path, dict):
        return None
    if path.get("type") == "path" and isinstance(path.get("path"), str):
        where = _code(relativize_path(path["path"]), 4000)
    elif path.get("type") == "glob_pattern" and isinstance(path.get("pattern"), str):
        where = f"pattern {_code(path['pattern'], 4000)}"
    elif path.get("type") == "special" and isinstance(path.get("value"), str):
        where = f"special {_code(path['value'], 4000)}"
    else:
        return None
    return f"{entry['access'].title()}: {where}"


def permission_view(permissions: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """(card lines, the grant) for ``item/permissions/requestApproval``.

    The grant is built only from what the lines show (Codex takes a granted
    subset, ``GrantedPermissionProfile``), so a tap never grants something
    the user didn't see. Anything Untether can't show is listed as not
    granted. Every path is shown: nothing is trimmed."""
    lines: list[str] = []
    grant: dict[str, Any] = {}
    skipped: list[str] = []
    for key, value in permissions.items():
        if value is None:
            continue
        if key == "network" and isinstance(value, dict):
            enabled = value.get("enabled")
            if isinstance(enabled, bool):
                lines.append(f"Network: {'on' if enabled else 'off'}")
                grant["network"] = {"enabled": enabled}
            skipped += [
                f"network.{k}"
                for k, v in value.items()
                if k != "enabled" and v is not None
            ]
        elif key == "fileSystem" and isinstance(value, dict):
            fs: dict[str, Any] = {}
            for name, item in value.items():
                if item is None:
                    continue
                if (
                    name in ("read", "write")
                    and isinstance(item, list)
                    and all(isinstance(p, str) for p in item)
                ):
                    if item:
                        shown = ", ".join(_code(relativize_path(p), 4000) for p in item)
                        lines.append(f"{name.title()}: {shown}")
                        fs[name] = list(item)
                elif name == "entries" and isinstance(item, list):
                    kept = []
                    for entry in item:
                        text = _entry_text(entry)
                        if text is None:
                            skipped.append("fileSystem.entries")
                        else:
                            lines.append(text)
                            kept.append(entry)
                    if kept:
                        fs["entries"] = kept
                elif name == "globScanMaxDepth" and isinstance(item, int):
                    lines.append(f"Glob scan depth: {item}")
                    fs[name] = item
                else:
                    skipped.append(f"fileSystem.{name}")
            if fs:
                grant["fileSystem"] = fs
        else:
            skipped.append(key)
    if skipped:
        lines.append(
            "Not granted from Telegram (Untether can't show it): "
            + escape_markdown(", ".join(sorted(set(skipped))))
        )
    return lines, grant


def build_card(
    request_id: str,
    method: str,
    params: Any,
    *,
    subagent: bool,
    file_changes: list[Any] | None,
    diff_preview: bool | None,
) -> Card:
    """The card for one decoded approval request (plan §5.3)."""
    labels: dict[str, str] = {}
    body: list[str] = []
    session_line = ""
    decisions: dict[str, Any]
    if isinstance(params, cas.CommandApprovalParams):
        # Always Codex's own command string, the one that runs (redacted);
        # the parsed commandActions only as an extra summary line.
        command = redact_url_secrets(params.command or "")
        summary = redact_url_secrets(_command_actions(params))
        net = params.network_approval_context or {}
        # Only for the row left once it is answered, so masked (#1774).
        label = _code(redact_error_secrets(summary or command))
        if params.network_approval_context is not None:
            host = str(net.get("host") or "?")
            protocol = net.get("protocol")
            what = f"Network access to {_code(host, 4000)}" + (
                f" ({escape_markdown(str(protocol))})" if protocol else ""
            )
            label = _code(host)
        elif params.kind == "writeStdin":
            what = "Send input to a running command"
        elif params.kind == "humanCommand":
            what = "Command needs your approval"
        else:
            what = "Run command"
        body.append(format_command_preview(command))
        if summary and summary != command:
            body.append(f"Codex reads it as: {inline_code(_short(summary, 200))}")
        if params.cwd and params.network_approval_context is None:
            body.append(f"in {_code(relativize_path(params.cwd), 4000)}")
        decisions = {"deny": "decline"}  # D2: always offered
        always_line = ""
        for raw in _command_decisions(params):
            if raw == "accept":
                decisions["approve"] = "accept"
            elif raw == "acceptForSession":
                decisions["session"] = "acceptForSession"
            elif raw == "cancel":
                decisions["stop"] = "cancel"
            elif raw == "decline":
                decisions["deny"] = "decline"
            elif isinstance(raw, dict) and (rule := _always_rule(raw)) is not None:
                decisions["always"] = raw
                short = _short(visible_controls(rule), _PREFIX_MAX)
                labels["always"] = f'📌 Always allow "{short}" (saved on this host)'
                always_line = (
                    f"📌 Always allow saves this rule: {_code(rule, 4000)}"
                    if short != " ".join(rule.split())
                    else ""
                )
            # anything else (e.g. a future decision) is skipped, never shown
        body.append(always_line)  # #1816: the whole rule when the button cuts it
        decisions.setdefault("approve", "accept")
    elif isinstance(params, cas.FileChangeApprovalParams):
        what = "Edit files"
        lines, hidden = _file_change_lines(
            file_changes or [], diff=diff_preview is not False
        )
        body.extend(lines)
        if hidden:
            body.append(
                f"⚠️ +{hidden} more file{'s' if hidden > 1 else ''} not shown, so "
                "this can't be approved here. Ask Codex for smaller steps."
            )
        label = next(
            (
                _code(redact_error_secrets(relativize_path(str(c.get("path")))))
                for c in file_changes or ()
                if isinstance(c, dict) and c.get("path")
            ),
            "files",
        )
        if params.grant_root:
            body.append(
                f"Asks to write under {_code(relativize_path(params.grant_root), 4000)}"
            )
        elif (session := _session_label(file_changes or [])) is not None:
            labels["session"], session_line = session
        decisions = {
            "approve": "accept",
            "session": "acceptForSession",
            "deny": "decline",
            "stop": "cancel",
        }
        if hidden:
            # #1823: never approve a change the card doesn't name.
            del decisions["approve"], decisions["session"]
    else:
        what = "Extra permissions"
        lines, grant = permission_view(params.permissions)
        body.extend(lines)
        label = "extra permissions"
        decisions = {
            "approve": {"permissions": grant, "scope": "turn"},
            "session": {"permissions": grant, "scope": "session"},
            "deny": {"permissions": {}, "scope": "turn"},
        }
    if not isinstance(params, cas.PermissionsApprovalParams):
        # Command and file answers are ``{"decision": …}``.
        decisions = {k: {"decision": v} for k, v in decisions.items()}
    # #1816: every card says why.
    body.append(reason_line(plain_reason(params.reason or "") or _WHY_UNKNOWN))
    # Only with its button: a card that hides a change has neither (#1823).
    if session_line and "session" in decisions:
        body.append(session_line)
    title = f"Permission Request [codex] - {what}" + (
        " (sub-agent)" if subagent else ""
    )
    text = "\n".join([title, *(line for line in body if line)])
    return Card(
        title=text,
        label=label,
        decisions=decisions,
        buttons=_keyboard(request_id, decisions, labels),
    )


def question_flow(
    params: cas.UserInputParams,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """#965: Codex's questions → the shared ask flow's shape, and the map
    from each flow question's text back to Codex's id. The flow keys its
    answers by text, so repeated texts get " (2)", " (3)"…"""
    questions: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    for q in params.questions[:MAX_QUESTIONS]:
        text = f"{q.header}: {q.question}" if q.header.strip() else q.question
        text = " ".join(text.split())
        if not q.question.strip() or q.id in ids.values():
            continue
        base, n = text, 2
        while text in ids:
            text, n = f"{base} ({n})", n + 1
        ids[text] = q.id
        questions.append(
            {
                "question": text,
                "options": [
                    {"label": o.label, "description": o.description}
                    for o in (q.options or [])[:MAX_OPTIONS]
                ],
                # #1712: named on the card, since they get no button.
                "more": [o.label for o in (q.options or [])[MAX_OPTIONS:]],
                "multiSelect": False,
                "id": q.id,
                "secret": q.is_secret,
            }
        )
    return questions, ids


def async_questions(item: cas.AgentMessageItem) -> list[dict[str, Any]]:
    """#1850: the ``{title, options}`` questions of an async question message
    in the shared ask flow's shape. Untyped on the wire: what can't be read
    is left out, and so is a repeated title (the flow keys answers by it)."""
    questions: dict[str, dict[str, Any]] = {}
    for raw in item.questions or []:
        title = raw.get("title") if isinstance(raw, dict) else None
        if not isinstance(title, str) or not title.strip():
            continue
        listed = raw.get("options")
        options = [
            o.strip()
            for o in (listed if isinstance(listed, list) else [])
            if isinstance(o, str) and o.strip()
        ]
        questions.setdefault(
            title.strip(),
            {
                "question": title.strip(),
                "options": [{"label": o} for o in options[:MAX_OPTIONS]],
                "more": options[MAX_OPTIONS:],
                "multiSelect": False,
            },
        )
    return list(questions.values())


def note_question_steer(
    run: CodexApprovals | None, steer_uuid: str, known: Collection[str] | None = None
) -> None:
    """#1850: a message steered in while one async question is open (``/steer
    <answer>``) is its answer. With several open nothing says which. ``known``:
    the questions its sender was checked against; not one asked since."""
    pending = [
        p for p in (run.pending.values() if run else ()) if p.method == ASYNC_QUESTION
    ]
    if any(steer_uuid in p.steer_uuids for p in pending):
        return  # the answer to a card
    waiting = [p for p in pending if p.answer is None]
    if len(waiting) == 1 and (
        known is None or any(run.pending.get(rid) is waiting[0] for rid in known)
    ):
        waiting[0].steer_uuids.add(steer_uuid)


def question_answers(
    request_id: str, pending: Pending, decision: Decision
) -> dict[str, Any]:
    """``ToolRequestUserInputResponse`` from a tap (``answers``: the option
    flow, by question text) or a typed reply (``answer``: the current
    question; options already tapped in the flow are kept)."""
    texts = dict(decision.answers or {})
    if decision.answer is not None:
        flow = _ASK_QUESTION_FLOWS.get(request_id)
        index = flow.current_index if flow is not None else 0
        if flow is not None:
            texts.update(flow.answers)
        order = list(pending.ids)
        texts[order[min(index, len(order) - 1)]] = decision.answer
    return {
        "answers": {
            pending.ids[text]: {"answers": [answer]}
            for text, answer in texts.items()
            if text in pending.ids
        }
    }


_SHIELD = "\N{SHIELD}\N{VARIATION SELECTOR-16}"
# review.status → (title verb, ok, warning level).
_REVIEW_OUTCOMES: dict[str, tuple[str, bool, bool]] = {
    "approved": ("Auto-review allowed", True, False),
    "denied": ("Auto-review denied", False, True),
    "timedOut": ("Auto-review timed out on", False, True),
    "aborted": ("Auto-review stopped on", False, False),
}


def review_action_text(action: Any) -> str:
    """What an auto-review looked at, from the ``[UNSTABLE]`` action payload
    (read as a dict: a missing key gives the bare type, never an error)."""
    if not isinstance(action, dict):
        return "an action"
    kind = action.get("type")
    if kind == "command" and isinstance(action.get("command"), str):
        return _code(redact_error_secrets(action["command"]))
    if kind == "execve" and isinstance(action.get("argv"), list):
        return _code(redact_error_secrets(" ".join(map(str, action["argv"]))))
    if kind == "applyPatch" and isinstance(action.get("files"), list):
        count = len(action["files"])
        return f"an edit to {count} file{'s' if count != 1 else ''}"
    if kind == "networkAccess" and isinstance(action.get("host"), str):
        return f"network access to {_code(action['host'])}"
    if kind == "mcpToolCall" and isinstance(action.get("toolName"), str):
        return f"MCP tool {_code(action['toolName'])}"
    if kind == "requestPermissions":
        return "extra permissions"
    if kind == "writeStdin":
        return "input to a running command"
    return _code(kind) if isinstance(kind, str) and kind else "an action"


def review_row(phase: str, params: dict[str, Any]) -> tuple[str, str, bool, bool]:
    """``item/autoApprovalReview/started|completed`` → (row id, title, ok,
    warning). The reviewer decides; nobody is asked (#963 Auto-review)."""
    review_id = params.get("reviewId")
    row_id = f"codex.review.{review_id if isinstance(review_id, str) else 'x'}"
    what = review_action_text(params.get("action"))
    if phase == "started":
        return row_id, f"{_SHIELD} Auto-review: {what}…", True, False
    review = params.get("review") if isinstance(params.get("review"), dict) else {}
    status = review.get("status")
    verb, ok, warn = _REVIEW_OUTCOMES.get(status, ("Auto-review", True, False))
    title = f"{_SHIELD} {verb} {what}"
    rationale = review.get("rationale")
    if not ok and isinstance(rationale, str) and rationale:
        title += (
            f": {escape_markdown(_short(redact_marked_up_secrets(rationale), 200))}"
        )
    return row_id, title, ok, warn


class CodexResponder:
    """Delivers a Telegram answer to the Codex request a card stands for."""

    engine = ENGINE
    callback_prefix = CALLBACK_PREFIX

    def is_alive(self, session_key: str) -> bool:
        run = _RUNS.get(session_key)
        return run is not None and run.peer.closed_reason is None

    async def respond(
        self, request_id: str, session_key: str, decision: Decision
    ) -> bool:
        run = _RUNS.get(session_key)
        pending = run.pending.get(request_id) if run is not None else None
        if run is None or pending is None:
            return False
        if pending.method == USER_INPUT:
            return await self._answer_question(run, request_id, pending, decision)
        if pending.method == ASYNC_QUESTION:
            return await self._steer_answer(run, request_id, pending, decision)
        if decision.action in pending.decisions:
            action = decision.action
        else:
            # A tap Untether didn't offer for this request: fail closed.
            action = "approve" if decision.approved else "deny"
            if action not in pending.decisions:
                return False
        try:
            written = await run.peer.reply(
                pending.rpc_id,
                pending.decisions[action],
                guard=lambda: not request_stopping(request_id),
            )
        except (CodexRpcClosed, CodexRpcWriteTimeout):
            return False
        if written:
            pending.answer = action
            logger.info(
                "codex.app_server.approval.answered",
                request_id=request_id,
                method=pending.method,
                action=action,
                decision=wire_name(pending.decisions[action]),
            )
        return written

    @staticmethod
    async def _answer_question(
        run: CodexApprovals, request_id: str, pending: Pending, decision: Decision
    ) -> bool:
        result = question_answers(request_id, pending, decision)
        # D5: the answer is in no store past the reply (the registry drops
        # the flow right after this returns).
        _REQUEST_TO_INPUT.pop(request_id, None)
        try:
            written = await run.peer.reply(
                pending.rpc_id, result, guard=lambda: not request_stopping(request_id)
            )
        except (CodexRpcClosed, CodexRpcWriteTimeout):
            return False
        if written:
            pending.answer = "answered"
            logger.info(
                "codex.app_server.question.answered",
                request_id=request_id,
                answered=len(result["answers"]),
                typed=decision.answer is not None,
                # Every answer sent, incl. an "Other" reply carried in the flow.
                answer_len=sum(
                    len(a) for v in result["answers"].values() for a in v["answers"]
                ),
                secret=pending.secret,
            )
        return written

    @staticmethod
    async def _steer_answer(
        run: CodexApprovals, request_id: str, pending: Pending, decision: Decision
    ) -> bool:
        """#1850: False when the turn can't take it any more; the question is
        then in its final."""
        from .codex_app_server import STEER_BACKEND

        answers = [
            (question, a["answers"][0])
            for question, a in question_answers(request_id, pending, decision)[
                "answers"
            ].items()
        ]
        _REQUEST_TO_INPUT.pop(request_id, None)  # it holds the answers too
        if not answers:
            return False  # a tap this card never offered
        several = sum(p.method == ASYNC_QUESTION for p in run.pending.values()) > 1
        text = (
            "\n\n".join(f"Q: {question}\nA: {answer}" for question, answer in answers)
            if several or len(pending.ids) > 1
            else answers[0][1]
        )
        session = run.session_key.removeprefix(f"{ENGINE}:")
        turn = STEER_BACKEND.get(session)
        chat = _REQUEST_TO_CHANNEL.get(request_id)

        def may_answer() -> bool:
            # Asked under the writer lock: the tap's own checks came earlier.
            return not request_stopping(request_id) and (
                turn is None
                or chat is None
                or arrival_mode.stricter_than_turn(
                    chat,
                    _REQUEST_TO_THREAD.get(request_id),
                    ENGINE,
                    turn.spawn_options,
                    None,
                )
                is None
            )

        # Before the write: Codex can read the answer before this task goes on.
        pending.answer = "answered"
        pending.steer_uuids.add(pending.answer_uuid)
        outcome = await STEER_BACKEND.steer(
            session, text, command_uuid=pending.answer_uuid, guard=may_answer
        )
        if outcome != "steered":
            pending.answer = None
        logger.info(
            "codex.app_server.async_question.answered",
            request_id=request_id,
            outcome=outcome,
            typed=decision.answer is not None,
            answer_len=len(text),
        )
        return outcome == "steered"


def wire_name(result: Any) -> str:
    """A decision for logs: the string, an object decision's key, or a
    permissions answer's scope (``deny`` when it grants nothing)."""
    if isinstance(result, dict) and "decision" in result:
        result = result["decision"]
    if isinstance(result, str):
        return result
    if isinstance(result, dict) and "permissions" in result:
        return f"grant:{result.get('scope')}" if result["permissions"] else "deny"
    if isinstance(result, dict) and result:
        return str(next(iter(result)))
    return "?"


RESPONDER = CodexResponder()
