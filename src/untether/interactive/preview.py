"""Diff / command previews for approval cards (#960).

Moved verbatim out of ``runners/claude.py`` (CC4). Takes Claude's tool names
and input shapes (``Edit`` / ``Write`` / ``Bash``); another engine maps its
own tools onto those shapes before calling it.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from ..background_status import escape_markdown
from ..markdown import backtick_fence, inline_code, visible_controls
from ..utils.error_display import bounded, redact_marked_up_secrets

_MAX_PREVIEW_LINES = 8
_MAX_LINE_LEN = 60


# Characters a client may draw as a line break, or not at all.
_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")


def _truncate(text: str, max_len: int) -> str:
    if len(text) > max_len:
        return f"{text[:max_len]}…({len(text) - max_len} more characters)"
    return text


def _fenced(lines: list[str], info: str = "diff") -> str:
    # The approval text is rendered as Markdown: bare ``+ x`` lines became
    # ``- x`` list items (an added line shown as removed) and the lines ran
    # together. A fenced block keeps them verbatim; the fence outruns any
    # backtick run in the content so it can't close early.
    body = _CONTROL_RE.sub(
        lambda m: f"\\u{ord(m[0]):04x}", visible_controls("\n".join(lines))
    )
    fence = backtick_fence(body, minimum=3)
    return f"{fence}{info}\n{body}\n{fence}"


def _replace_all_note(tool_input: dict[str, Any]) -> str:
    # #1834: the old and new text alone read as one change.
    if not tool_input.get("replace_all"):
        return ""
    return "\n⚠️ Replaces every match in this file"


def _cut_note(total: int, shown: int) -> str:
    # #1886: as for a shortened command.
    if total <= shown:
        return ""
    return (
        f"\n⚠️ long change ({total} lines): {total - shown} aren't shown — "
        "Deny unless you know what it writes"
    )


EMPTIES_NOTE = "⚠️ Empties this file: everything in it is deleted."
_HUNK_RE = re.compile(r"@@ -(\d+)(?:,\d+)? \+\d+(?:,(\d+))? @@")


def diff_empties_file(diff: str, path: str = "") -> bool:
    """#1932: a unified diff after which nothing, or only blank lines, is left.
    Codex puts a line of context around a hunk (0.180.0), so one without any
    that starts at line 1 is the whole file. After a blank line of context the
    file at *path* can go on: then all its text has to be in the removed lines."""
    head, _, body = diff.partition("\n")
    hunk = _HUNK_RE.match(head)
    if hunk is None:
        return False
    lines = [x for x in body.rstrip("\n").split("\n") if not _HUNK_RE.match(x)]
    removed = sum(line[:1] == "-" and bool(line[1:].strip()) for line in lines)
    if not removed or any(
        line[:1] not in ("-", "\\") and line[1:].strip() for line in lines
    ):
        return False
    if hunk[1] == "1" and all(line[:1] in ("-", "+", "\\") for line in lines):
        return True
    # Longer than this, there's more in it than the diff removes.
    most = min(4 * len(diff) + 4096, 1_000_000)
    try:
        if not os.path.isfile(path):
            return False
        with open(path, "rb") as file:
            old = file.read(most + 1)
    except OSError:
        return False
    kept = sum(bool(line.strip()) for line in old.split(b"\n"))
    return len(old) <= most and kept == removed


def format_empty_change(
    tool_name: str, tool_input: dict[str, Any], *, real_path: str | None = None
) -> str:
    """#1886: a Write with no content or only blank lines (#1932: a lone "+"
    reads as an added line), or an Edit with neither old nor new text:
    the file and what Approve does to it, with no diff to show. Else "".
    ``real_path``: the file to look for, if ``file_path`` was made readable."""
    from ..utils.paths import get_run_base_dir, relativize_path

    path = str(tool_input.get("file_path") or "")
    content = str(tool_input.get("content") or "")
    if tool_name == "Write" and not content.strip():
        there = os.path.join(get_run_base_dir() or os.getcwd(), real_path or path)
        note = (
            EMPTIES_NOTE
            if path and os.path.exists(there)
            else f"Creates this file, {'with only blank lines' if content else 'empty'}."
        )
    elif tool_name == "Edit" and not (
        tool_input.get("old_string") or tool_input.get("new_string")
    ):
        note = "⚠️ This edit has no old and no new text."
    else:
        return ""
    name = visible_controls(relativize_path(path)).replace("\n", "\\n")
    return f"📝 {inline_code(name)}\n{note}" if path else note


def format_command_preview(command: str, max_len: int = 1000) -> str:
    """The exact command an approval runs (#963): ``$ `cmd``` or a fenced
    block, cut only past *max_len* with the cut said out loud."""
    # Escape before the cut: a Cf character grows six-fold (#1586 review).
    command = visible_controls(command.strip("\n"))
    if not command:
        return ""
    shown = command[:max_len]
    cut = len(command) - len(shown)
    if len(shown.splitlines()) > 1:
        text = f"$\n{_fenced(shown.splitlines(), info='sh')}"
    else:
        text = f"$ {inline_code(shown)}"
    return text + (f"\n…({cut} more characters not shown)" if cut else "")


def format_unified_diff_preview(path: str, diff: str) -> str:
    """A unified diff (Codex's ``fileChange`` update, #963) as the same
    compact fenced preview: hunk headers dropped, 8 lines of 60 columns."""
    # Not splitlines(): it also breaks on U+2028, a form feed or a lone CR.
    lines = [line for line in diff.split("\n") if line]
    # #1825: past the first hunk header, "--- x" is a removed "-- x" line.
    hunk = next((n for n, line in enumerate(lines) if line.startswith("@@")), 0)
    lines = [
        line
        for n, line in enumerate(lines)
        if not line.startswith("@@")
        and not (n < hunk and line.startswith(("--- ", "+++ ")))
    ]
    if not lines:
        return ""
    from ..utils.paths import relativize_path

    out = [f"📝 {relativize_path(path)}"] if path else []
    out.extend(_truncate(line, _MAX_LINE_LEN) for line in lines[:_MAX_PREVIEW_LINES])
    if len(lines) > _MAX_PREVIEW_LINES:
        out.append(f"  …({len(lines) - _MAX_PREVIEW_LINES} more lines)")
    return _fenced(out) + _cut_note(len(lines), _MAX_PREVIEW_LINES)


def format_diff_preview(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Format a compact diff preview for Edit/Write tool approval messages."""
    max_preview_lines = _MAX_PREVIEW_LINES
    max_line_len = _MAX_LINE_LEN

    if tool_name == "Edit":
        file_path = tool_input.get("file_path", "")
        old_string = tool_input.get("old_string", "")
        new_string = tool_input.get("new_string", "")
        if not old_string and not new_string:
            return ""
        lines: list[str] = []
        if file_path:
            from ..utils.paths import relativize_path

            lines.append(f"📝 {relativize_path(file_path)}")
        old_lines = old_string.splitlines()
        new_lines = new_string.splitlines()
        # Show removed/added lines
        half = max_preview_lines // 2
        lines.extend(f"- {_truncate(line, max_line_len)}" for line in old_lines[:half])
        if len(old_lines) > half:
            lines.append(f"  …({len(old_lines) - half} more removed)")
        lines.extend(f"+ {_truncate(line, max_line_len)}" for line in new_lines[:half])
        if len(new_lines) > half:
            lines.append(f"  …({len(new_lines) - half} more added)")
        return (
            _fenced(lines)
            + _cut_note(
                len(old_lines) + len(new_lines),
                min(len(old_lines), half) + min(len(new_lines), half),
            )
            + _replace_all_note(tool_input)
        )

    if tool_name == "Write":
        file_path = tool_input.get("file_path", "")
        content = tool_input.get("content", "")
        if not content.strip():
            return ""  # ``format_empty_change`` says what it does
        lines = []
        if file_path:
            from ..utils.paths import relativize_path

            lines.append(f"📝 {relativize_path(file_path)}")
        content_lines = content.splitlines()
        line_count = len(content_lines)
        for line in content_lines[:max_preview_lines]:
            lines.append(f"+ {_truncate(line, max_line_len)}")
        if line_count > max_preview_lines:
            lines.append(f"  …({line_count - max_preview_lines} more lines)")
        return _fenced(lines) + _cut_note(line_count, max_preview_lines)

    if tool_name == "Bash":
        return format_input_preview(tool_name, tool_input)

    return ""


_REASON_MAX = 600


def plain_reason(text: str) -> str:
    """Why an engine asks (#1816), as plain text on one line: secrets masked
    before the cut, and a cut said out loud."""
    text = " ".join(text.split())
    read = bounded(text)
    beyond = len(text) - len(read)
    text = visible_controls(redact_marked_up_secrets(read))
    shown = text[:_REASON_MAX]
    cut = len(text) - len(shown) + beyond
    return shown + (f"…({cut} more characters not shown)" if cut else "")


def reason_line(reason: str) -> str:
    """An approval card's "why" line, from :func:`plain_reason` text."""
    return f"Reason: {escape_markdown(reason)}"


_INPUT_PREVIEW_MAX = 600
# Answered on a card of their own.
_NO_INPUT_DUMP = frozenset({"ExitPlanMode", "AskUserQuestion"})
_CHANGE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def format_input_preview(tool_name: str, tool_input: Any) -> str:
    """What Approve allows, for a card with no diff preview (#1586).

    Bash: the command with any cut stated (#963) and a sandbox opt-out
    called out. Any other tool (Edit/Write too: the caller adds this only
    when no diff was rendered): a bounded JSON dump of its input,
    since Approve sends the whole input back unchanged.
    """
    if not isinstance(tool_input, dict) or not tool_input:
        return ""
    if tool_name == "Bash":
        text = format_command_preview(str(tool_input.get("command") or ""))
        if tool_input.get("dangerouslyDisableSandbox"):
            text += "\n⚠️ runs outside the sandbox (dangerouslyDisableSandbox)"
        return text.strip("\n")
    if tool_name in _NO_INPUT_DUMP:
        return ""
    if empty := format_empty_change(tool_name, tool_input):
        return empty
    body = json.dumps(tool_input, ensure_ascii=False, indent=1, default=str)
    # Escape before the cut so the stated count holds (#1586 review). Not
    # redacted on purpose: the approver must see exactly what Approve runs.
    body = visible_controls(body)
    shown = body[:_INPUT_PREVIEW_MAX]
    cut = len(body) - len(shown)
    text = _fenced(shown.splitlines(), info="json")
    if cut:
        text += f"\n…({cut} more characters not shown)"
        if tool_name in _CHANGE_TOOLS:  # #1932: as under a cut diff
            text += (
                f"\n⚠️ long change: {cut} characters aren't shown — "
                "Deny unless you know what it writes"
            )
    return text + _replace_all_note(tool_input)
