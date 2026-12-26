"""User-facing error sanitisation.

Exceptions from third-party libraries (OpenAI client, aiohttp, OS layer, etc.)
often embed absolute paths, URLs, stack frames, or internal class names that
are useful for debugging but leak environmental detail to end users. Helpers
here produce short, display-safe strings for Telegram reply bodies and keep
the full exception available for structlog at ``logger.error`` level.

Used by voice transcription error paths (#200) and command-dispatch error
paths (#201), and ``redact_url_secrets`` by engine error cards (#1151).
Mirrors the path/URL regex approach already used by
``runner._sanitise_stderr`` (#191).
"""

from __future__ import annotations

import re
import sys
import unicodedata
from collections.abc import Callable

from ..logging import URL_USERINFO_RE, redact_secrets

# Match POSIX-style absolute paths with at least two components after the
# leading slash, e.g. ``/home/nathan/foo`` or ``/var/log/bar``. Matches are
# replaced with ``[path]``.
# #1740: only the docs pages our own messages point to are kept (group 1);
# any other relative path is masked too, since it could hide an absolute one.
_ABS_PATH_RE = re.compile(
    r"((?<![\w./-])docs/(?:explanation|faq|how-to|reference|tutorials)/"
    r"(?:[\w-]+/)*[\w-]+\.md(?![\w/-]))"
    r"|/[\w./-]{3,}/[\w.-]+"
)

# Match URLs. Replaced with ``[url]``. Lifted from runner._URL_RE.
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")

# Credential-shaped tokens (``sk-…`` keys, ``Bearer …``, ``api_key=…``, bot
# tokens…) are masked as ``[secret]`` by the pattern set shared with the log
# redactor (#1599: ``logging.redact_secrets``). It runs after URL stripping so
# the bearer pattern doesn't swallow URL-encoded paths.
_SECRET_MARKER = "[secret]"

# Default character cap for user-facing error bodies. Telegram callback
# toasts are capped at ~200 chars by Bot API; we use the same budget for
# consistency across send() and answer_callback_query.
_DEFAULT_MAX_CHARS = 200


def user_safe_error(
    exc: BaseException | str,
    *,
    fallback: str,
    max_chars: int = _DEFAULT_MAX_CHARS,
) -> str:
    """Return a short, display-safe string describing *exc*.

    Strips absolute paths and URLs, caps length to *max_chars*, and falls
    back to *fallback* if the sanitised message is empty. Exception class
    names are not leaked — callers can log them separately via structlog's
    ``error_type`` field.
    """
    text = str(exc) if not isinstance(exc, str) else exc
    # URL regex first — the path regex would otherwise match the URL's own
    # path segment (``https://host/a/b`` → ``https:[path]``).
    text = _URL_RE.sub("[url]", text)
    text = redact_secrets(text, marker=_SECRET_MARKER)
    text = _ABS_PATH_RE.sub(lambda m: m[1] or "[path]", text)
    text = text.strip()
    if not text:
        return fallback
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


# #1196: the next step for each family of command error replies.
DIRECTIVE_NEXT_STEP = (
    "Fix the directive at the start of your message, then send it again."
)
RUN_CWD_NEXT_STEP = (
    "Check the @branch in your message (if any) and this project's settings in"
    " untether.toml, then send your message again."
)
ENGINE_UNAVAILABLE_NEXT_STEP = (
    "Check that the engine's CLI is installed on the host and its settings in"
    " untether.toml, or switch engines in /config."
)
# #1196: replaces "(no config path)" on every settings command.
NO_CONFIG_PATH = (
    "\N{EM DASH} Untether wasn't started from an untether.toml, so there's"
    " nowhere to save this setting. Restart it with a config file to change it."
)


def error_reply(
    exc: BaseException | str, next_step: str, *, keep_paths: bool = False
) -> str:
    """#1196: a command's error reply \N{EM DASH} the sanitised error, then
    what to do about it. ``keep_paths`` keeps the path the user must fix (a
    project or worktree directory) and masks only secrets."""
    error = (
        redact_error_secrets(str(exc)).strip() or "Something went wrong."
        if keep_paths
        else user_safe_error(exc, fallback="Something went wrong.")
    )
    return f"\N{CROSS MARK} {error}\n{next_step}"


def redact_error_secrets(text: str) -> str:
    """#1196: an engine error for a card \N{EM DASH} credential-shaped tokens
    masked, then ``redact_url_secrets``. Unlike ``user_safe_error`` it keeps
    the text's length, paths and URLs readable."""
    # A URL parameter ``redact_url_secrets`` already masked keeps its marker,
    # but only when the marker is the whole value (``key=abc[REDACTED`` is not).
    return redact_secrets(redact_url_secrets(text), marker=_SECRET_MARKER)


# #1816: Markdown and invisible characters (``Cf``) that can hide a secret from
# the patterns. Each run is matched once, from its start, so long ones stay
# linear.
_CF = "".join(
    chr(c)
    for c in range(0x80, sys.maxunicode + 1)
    if unicodedata.category(chr(c)) == "Cf"
)
_MARKUP = rf"[*`~\\{_CF}]"
_MARKUP_RUN_RE = re.compile(rf"{_MARKUP}++")
# ``markdown.visible_controls`` writes a zero-width space as ``\u200b``.
_SHOWN_CONTROL_RE = re.compile(r"\\u[0-9a-f]{4}")
# Before a space it isn't part of a value: ``token: ** x``, ``*Bearer* x``.
_TRAILING_MARKUP_RE = re.compile(rf"(?<!{_MARKUP})(?<!_)(?:{_MARKUP}|_)++(?=\s|$)")
_UNDERSCORE_BEFORE_MARK_RE = re.compile(r"(?<=[^\W_])_++(?=\x00)")
_EDGE_UNDERSCORE_RE = re.compile(r"(?<!\w)_++|(?<=[^\W_])_++(?!\w)")
# How a secret starts, itself cut by markup (``\x00``) or straight after some.
# A run of marks and underscores is tried from its start only: from each of its
# characters, a long one took seconds.
_SECRET_START_RE = re.compile(
    r"(?i)(?<![_\x00])(?:(?<![^\W_])|(?=[_\x00]))([_\x00]*+)((?:"
    + "|".join(
        "\x00?".join(re.escape(ch) for ch in start)
        for start in (
            *("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "gsk_"),
            *("glpat-", "xox", "npm_", "AKIA", "ASIA", "eyJ", "Bearer", "http", "bot"),
            *("Authorization", "password", "passwd", "secret", "token", "apikey"),
            *("api_key", "api-key", "access", "private", "refresh", "auth", "session"),
        )
    )
    # A bot id, and a command-line flag.
    + r"|(?:\d\x00?){6,14}(?=:|%3a)|-\x00?-(?=[a-z0-9\x00-]{1,24}\s))\x00?)"
)
# A word with several edges: only the first can be where a key starts, the
# others are inside it (``sk-c`` + ``bot…``).
_LATER_EDGES_RE = re.compile(r"\x01[^\s\x01]*+(?:\x01[^\s\x01]*+)++")
# The rest of a key that markup cut in two, once its first half is masked.
_REST_OF_KEY_RE = re.compile(
    r"(\[secret\]|\[REDACTED\])[\x00\x01_]++(?=[.+/=\x00\x01-]*+\w)\S++"
)
# Its start, when what follows the cut looks like a key of its own.
_HEAD_OF_KEY_RE = re.compile(r"(?<![\w-])[\w-]{4,}+[\x00\x01](?=\[secret\])")
# A bot token run on by the word after it, longer than the shared pattern takes.
_LONG_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}")
# A scheme cut by markup would be masked as if it were the credential, which
# then stayed (``Authorization: Ba**sic** x``).
_SCHEME_RE = re.compile(
    r"(?i)("
    + "\x00?".join("authorization")
    + r"[_\x00]*+\s*+[:=]\s*+)[_\x00]*+([a-z][\w\x00-]{1,40}?)[_\x00]*+(?=[\s:=])"
)


def _drop_later_edges(match: re.Match[str]) -> str:
    return "\x01" + match[0].replace("\x01", "")


def _join_secret_start(match: re.Match[str]) -> str:
    marks, start = match[1], match[2].replace("\x00", "")
    if not match.string[match.start() - 1 : match.start()].isalnum():
        return start
    return f"\x01{start}" if "\x00" in marks else f"{marks}{start}"


def _mask_with_rest(text: str) -> str:
    masked = _REST_OF_KEY_RE.sub(r"\1", redact_error_secrets(text))
    masked = _HEAD_OF_KEY_RE.sub("", masked)
    return _LONG_BOT_TOKEN_RE.sub(_SECRET_MARKER, masked)


def _readings(text: str, mask: Callable[[str], str]) -> str:
    """*text* without its markup, masked in every reading on the way. A mark
    (``\\x00``) first ends a word, then only before ``_`` (``key\\_old``), then
    nowhere; then the underscores around a word go. A secret that starts right
    after a word keeps an edge (``\\x01``) until the last reading."""
    text = _TRAILING_MARKUP_RE.sub("", _SHOWN_CONTROL_RE.sub("\u200b", text))
    text = _MARKUP_RUN_RE.sub("\x00", text)
    text = mask(_SCHEME_RE.sub(lambda m: m[1] + m[2].replace("\x00", ""), text))
    text = _SECRET_START_RE.sub(_join_secret_start, text)
    text = mask(_UNDERSCORE_BEFORE_MARK_RE.sub("", text))
    text = mask(re.sub("\x00(?!_)", "", text))
    # An edge inside a key (its second half read like a start of its own).
    whole = mask(text.replace("\x01", ""))
    if whole.count(_SECRET_MARKER) > text.count(_SECRET_MARKER):
        text = whole
    text = mask(text.replace("\x00", ""))
    text = mask(_EDGE_UNDERSCORE_RE.sub("", text))
    text = mask(_LATER_EDGES_RE.sub(_drop_later_edges, text))
    return mask(text.replace("\x01", ""))


# Far more than any notice, push or card reason shows.
MARKED_UP_MAX = 4000


def bounded(text: str) -> str:
    """The start of *text*, at most :data:`MARKED_UP_MAX` characters, cut before
    a whole word: part of a key no longer looks like one."""
    if len(text) <= MARKED_UP_MAX:
        return text
    head = text[:MARKED_UP_MAX]
    return head[: max(head.rfind(" "), head.rfind("\n"), 0)]


def redact_marked_up_secrets(text: str) -> str:
    """``redact_error_secrets`` for free text that may hold Markdown: a value
    masked in any reading stays masked, as each reading starts from the masked
    text of the one before. The markup is dropped only when a secret was
    behind it."""
    if len(text) > MARKED_UP_MAX:
        return f"{redact_marked_up_secrets(bounded(text))}…"
    masked = redact_error_secrets(text)
    if "_" not in text and not _MARKUP_RUN_RE.search(text):
        return masked
    found = _readings(text, _mask_with_rest)
    plain = _readings(masked, str)
    return masked if found.split() == plain.split() else found


# #1151: an engine's own error text (OpenCode ``error`` event, Codex
# ``turn.failed`` / API-error JSON, a Claude error ``result``, Pi
# ``errorMessage``) can quote a URL — a model id the user set, a provider's
# callback or sign-in link. The URL is kept readable (scheme, host and path
# tell the user what failed) but its userinfo and every query / fragment
# parameter value are masked: the same markers the logs use (#841, #1065),
# applied unconditionally because a card is never the place to read a
# parameter's value. Any scheme, any case, like ``runner._URL_RE`` (#1033); a
# JSON-escaped ``&`` separator stays inside the URL so a parameter after
# it is masked too.
_ERROR_URL_RE = re.compile(
    r"[a-z][a-z0-9+.-]{1,20}://(?:[^\s\"'<>\\]|\\u0026)*", re.IGNORECASE
)
_PARAM_SEP_RE = re.compile(r"(&|\\u0026)")
# Sentence punctuation after a URL in prose is not part of it.
_URL_TRAILING_PUNCT = ".,;:!?)]}"
_REDACTED = "[REDACTED]"


def _redact_params(segment: str) -> str:
    pieces = _PARAM_SEP_RE.split(segment)
    for index in range(0, len(pieces), 2):
        name, sep, value = pieces[index].partition("=")
        # Only ``name=value``: a bare ``#section`` anchor or ``?flag`` is kept,
        # and so is a value that is already a marker.
        if sep and value and not value.startswith("[REDACTED"):
            pieces[index] = f"{name}={_REDACTED}"
    return "".join(pieces)


def _redact_url(match: re.Match[str]) -> str:
    url = match.group(0)
    body = url.rstrip(_URL_TRAILING_PUNCT)
    tail = url[len(body) :]
    fragment: str | None = None
    hash_at = body.find("#")
    if hash_at >= 0:
        body, fragment = body[:hash_at], body[hash_at + 1 :]
    query_at = body.find("?")
    if query_at >= 0:
        body = f"{body[: query_at + 1]}{_redact_params(body[query_at + 1 :])}"
    if fragment is not None:
        body = f"{body}#{_redact_params(fragment)}"
    return f"{body}{tail}"


def redact_url_secrets(text: str) -> str:
    """Mask URL userinfo and query / fragment parameter values in *text*.

    Everything else is left exactly as it was: prose, paths, a URL with no
    query, and the ``[url]`` / ``[path]`` markers an earlier sanitiser
    (``runner._sanitise_stderr``, ``redact_agy_text``) already wrote — so the
    pass is idempotent and safe on text that went through either.
    """
    if "://" not in text:
        return text
    text = URL_USERINFO_RE.sub(f"://{_REDACTED}@", text)
    return _ERROR_URL_RE.sub(_redact_url, text)
