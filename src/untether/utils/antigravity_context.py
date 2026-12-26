"""Context windows for Antigravity's ``~N% ctx`` (#979).

Custom, because agy has no native source: its ``contextWindow`` is a user
setting (empty for every model on 1.3.3), no line of the run stream names a
window, and ``/context`` is refused in print mode. See the register in
``docs/reference/runners/antigravity/runner.md``; retire this table when agy
reports a window in the stream.

The figures are the input limits on Google's own model pages, read
2026-10-12. Where Google's Antigravity models page names a smaller window
(Helium and Neon, "up to 512K tokens", read 2026-12-26, #1749), the smaller
one is used: a % that reads low hides a conversation that is nearly full.
agy compacts on its own schedule, so a percentage of these can read low.
"""

from __future__ import annotations

import re

_GEMINI_WINDOW = 1_048_576
_ANTIGRAVITY_512K = 512_000  # Google's page doesn't say which "K"

# agy's base model id (``agy models``, ``-p /model``) → window in tokens. A
# model missing here shows no percentage at all. The figures are Google's
# published ones, except where a comment says a row is assumed or chosen.
AGY_CONTEXT_WINDOWS: dict[str, int] = {
    "gemini-3.8-flash": _GEMINI_WINDOW,
    "gemini-3.7-flash": _GEMINI_WINDOW,
    "gemini-3.6-flash": _GEMINI_WINDOW,
    # Assumption: Google's page is for the API model
    # ``gemini-3.1-pro-preview``; that agy's ``gemini-3.1-pro`` is that model
    # is taken from the name, not stated anywhere.
    "gemini-3.1-pro": _GEMINI_WINDOW,
    # Google Cloud's hosted partner models.
    "claude-opus-5-5": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "gpt-oss-120b": 131_072,
    # #1475: the ids agy 1.5.25 lists (``agy models``). Google AI Studio's
    # "What's new in Gemini 4 Carbon" / "... Neon" pages (read 2026-12-06):
    # one 1,048,576-token window for input, thinking and output. For Neon the
    # Antigravity page is smaller (#1749).
    "gemini-4-neon": _ANTIGRAVITY_512K,
    "gemini-4-carbon": _GEMINI_WINDOW,
    "gemini-4-hydrogen": _GEMINI_WINDOW,
    # #1749: Google's API pages and agy 1.6.4's status line say 1,048,576 for
    # Helium. An Orchestrator conversation is shared by a planner and an
    # executor (Helium by default), so it gets the smaller window too: that is
    # inferred, no Google page gives one.
    "gemini-helium": _ANTIGRAVITY_512K,
    "gemini-pro-orchestrator": _ANTIGRAVITY_512K,
    "gemini-pro-orchestrator-neon": _ANTIGRAVITY_512K,
}

# agy's ids can carry the effort as a suffix (``gemini-3.8-flash-low``).
EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$")


def context_window_for(model: str | None) -> int | None:
    """The published window for agy's *model* id, or None.

    Exact match on the id with one effort suffix removed. No fuzzy match,
    no label match and no default: an unknown model has no window."""
    if not model or not isinstance(model, str):
        return None
    return AGY_CONTEXT_WINDOWS.get(EFFORT_SUFFIX_RE.sub("", model, count=1))


def context_pct(used: int, window: int) -> int:
    """*used* of *window* in whole percent, rounded half up, 0 to 100."""
    if window <= 0 or used <= 0:
        return 0
    return min(100, (used * 200 + window) // (2 * window))
