from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from .config import ProjectsConfig
from .context import RunContext
from .markdown import starts_with_pictograph
from .model import EngineId


@dataclass(frozen=True, slots=True)
class ParsedDirectives:
    prompt: str
    engine: EngineId | None
    project: str | None
    branch: str | None


class DirectiveError(RuntimeError):
    pass


# A Telegram username: 4-32 letters, digits or `_`. Telegram turns a leading
# `@name` of this shape into a mention; `@feat/x`, `@fix-1` or `@v1.2` can't be.
_MENTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")


def parse_directives(
    text: str,
    *,
    engine_ids: tuple[EngineId, ...],
    projects: ProjectsConfig,
    branch_exists: Callable[[str], bool] | None = None,
) -> ParsedDirectives:
    if not text:
        return ParsedDirectives(prompt="", engine=None, project=None, branch=None)

    lines = text.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.strip()), None)
    if idx is None:
        return ParsedDirectives(prompt=text, engine=None, project=None, branch=None)

    line = lines[idx].lstrip()
    tokens = line.split()
    if not tokens:
        return ParsedDirectives(prompt=text, engine=None, project=None, branch=None)

    engine_map = {engine.lower(): engine for engine in engine_ids}
    project_map = {alias.lower(): alias for alias in projects.projects}

    engine: EngineId | None = None
    project: str | None = None
    branch: str | None = None
    consumed = 0

    for token in tokens:
        if token.startswith("/"):
            name = token[1:]
            if "@" in name:
                name = name.split("@", 1)[0]
            if not name:
                break
            key = name.lower()
            engine_candidate = engine_map.get(key)
            project_candidate = project_map.get(key)
            if engine_candidate is not None:
                if engine is not None:
                    raise DirectiveError("multiple engine directives")
                engine = engine_candidate
                consumed += 1
                continue
            if project_candidate is not None:
                if project is not None:
                    raise DirectiveError("multiple project directives")
                project = project_candidate
                consumed += 1
                continue
            break
        if token.startswith("@"):
            value = token[1:]
            if not value:
                break
            if (
                project is None
                and _MENTION.fullmatch(value)
                and not (branch_exists is not None and branch_exists(value))
            ):
                # #1278/#1383: `@untether_bot fix it` or `@alice can you…`
                # mentions someone; it isn't a branch. A username-shaped
                # `@name` is a branch only after `/<project>` or when that
                # branch already exists, so a mention never creates one.
                consumed += 1
                continue
            if branch is not None:
                raise DirectiveError("multiple @branch directives")
            branch = value
            consumed += 1
            continue
        break

    if consumed == 0:
        return ParsedDirectives(prompt=text, engine=None, project=None, branch=None)

    if consumed < len(tokens):
        remainder = " ".join(tokens[consumed:])
        lines[idx] = remainder
    else:
        lines.pop(idx)

    prompt = "\n".join(lines).strip()
    return ParsedDirectives(
        prompt=prompt, engine=engine, project=project, branch=branch
    )


def _unquote(line: str) -> str:
    return line.strip().strip("`").strip()


def _is_info_line(line: str) -> bool:
    return _unquote(line).startswith("\N{LABEL} ")


def _context_line_tokens(line: str) -> list[str]:
    """The words after ``dir:`` / ``ctx:``; empty when *line* isn't one of
    Untether's. #1828: a ``dir:`` without the 🏷 is the answer's own text
    (YAML, say). A plain ``ctx:`` is the footer from before the 🏷."""
    words = _unquote(line).removeprefix("\N{LABEL} ").strip()
    prefixes = ("ctx:", "dir:") if _is_info_line(line) else ("ctx:",)
    return words.split(":", 1)[1].split() if words.lower().startswith(prefixes) else []


def has_context_line(text: str) -> bool:
    return any(_context_line_tokens(line) for line in text.splitlines())


# The lines Untether put under an old ``ctx:`` line (up to v0.30), each whole: the
# run's cost, Claude's usage limits, the resume line. Any other emoji line is the
# answer's own.
_OLD_FOOTER_LINE = re.compile(
    r"\s*(?:"
    r"💰 \$\d+\.\d+(?: · \d+ turns)?(?: · (?:\d+m )?[\d.]+s API)?"
    r"(?: · [\d.]+[kM]? in / [\d.]+[kM]? out)?"
    r"|(?:⚡|⚠️) 5h: \d+%(?: \([\w ]+\))?"
    r"(?: \| (?:7d|Weekly): \d+%(?: — approaching limit)?(?: \([\w ]+\))?)?"
    r"|🛑 5h limit hit — resets in [\w ]+"
    r"|\u21a9\ufe0f? `?(?:claude|codex|opencode|pi|gemini|amp) .+"
    r")\s*"
)


def _footer_index(lines: list[str]) -> int | None:
    """Where one of Untether's messages names its project: its last 🏷 line, or
    without any, its last old-style ``ctx:`` line. None if more of the answer
    follows: then the answer quotes it (#1828, #1870). Every footer line
    Untether adds starts with an emoji."""
    found = [i for i, line in enumerate(lines) if _is_info_line(line)]
    ours: Callable[[str], object] = starts_with_pictograph
    if not found:
        found = [i for i, line in enumerate(lines) if _context_line_tokens(line)]
        ours = _OLD_FOOTER_LINE.fullmatch
    if not found or any(
        below.strip() and not ours(below) for below in lines[found[-1] + 1 :]
    ):
        return None
    return found[-1]


def shows_context_footer(text: str) -> bool:
    """Whether *text* was sent with the 🏷 line shown (or an old ``ctx:`` one)."""
    return _footer_index(text.splitlines()) is not None


def strip_context_lines(text: str) -> str:
    """*text* without the lines ``parse_context_line`` would read (#243)."""
    return "\n".join(
        line for line in text.splitlines() if not _context_line_tokens(line)
    )


def parse_context_line(
    text: str | None, *, projects: ProjectsConfig
) -> RunContext | None:
    """The project and branch in the footer of one of Untether's messages. A
    removed project is refused, unless an old ``ctx:`` line may not be ours."""
    lines = (text or "").splitlines()
    index = _footer_index(lines)
    if index is None:
        return None
    tokens = _context_line_tokens(lines[index])
    if not tokens:
        return None
    project = tokens[0]
    branch = None
    if len(tokens) >= 2:
        if tokens[1] == "@" and len(tokens) >= 3:
            branch = tokens[2]
        elif tokens[1].startswith("@"):
            branch = tokens[1][1:]
    project_key = project.lower()
    if project_key not in projects.projects:
        if not _is_info_line(lines[index]) and not any(
            line.lstrip().startswith("\u21a9") for line in lines[index + 1 :]
        ):
            return None  # ours only above our own ↩️ resume line
        raise DirectiveError(
            f"unknown project {project!r} in ctx line; start a new thread or "
            "add it back to your config"
        )
    return RunContext(project=project_key, branch=branch)


def format_context_line(
    context: RunContext | None, *, projects: ProjectsConfig
) -> str | None:
    if context is None or context.project is None:
        return None
    project_cfg = projects.projects.get(context.project)
    alias = project_cfg.alias if project_cfg is not None else context.project
    if context.branch:
        return f"dir: {alias} @{context.branch}"
    return f"dir: {alias}"
