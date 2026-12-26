from __future__ import annotations

import errno
import io
import os
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TextIO, cast

import structlog
from structlog.types import Processor

# #1599: this module holds the ONE credential pattern set. ``redact_secrets``
# runs it for the log redactor (``_redact_text``) and for the card / export
# redactor (``utils.error_display.redact_error_secrets``); each keeps its own
# URL pass and its own markers. Add a new shape here, never in one of them.
#
# ``%3A`` is a URL-encoded ``:`` (a bot token quoted inside a URL).
TELEGRAM_TOKEN_RE = re.compile(r"bot\d+(?::|%3[Aa])[A-Za-z0-9_-]+")
TELEGRAM_BARE_TOKEN_RE = re.compile(r"\b\d+(?::|%3[Aa])[A-Za-z0-9_-]{10,}\b")
# On a card, six digits or more: a bot id, not a ``file.py:123:`` line number.
# The secret part has a token's length (35 characters; Telegram's own docs
# example has 34), so ``1735689600:1735689700:…`` (epoch-like numbers) is kept.
_TELEGRAM_BARE_CARD_RE = re.compile(
    r"\b\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{30,40}(?![A-Za-z0-9_-])"
)
# ``sk-…``: OpenAI classic and project keys (#213), Anthropic ``sk-ant-api03-``
# / ``sk-ant-oat01-``, OpenRouter ``sk-or-v1-`` and any other ``sk-<vendor>-``
# key (#1599: the hyphen after ``sk-ant`` used to end the match). Any left
# context (``=``, ``%3D``, a newline) except a hyphenated id (``task-sk-…``).
# A hyphenated tail must be 20+ characters, so ``sk-learn-model-version-123``
# is kept.
OPENAI_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9]-)sk-(?:[A-Za-z0-9_]+-[A-Za-z0-9_-]{20,}|[A-Za-z0-9_]{16,}\b)"
)
# Cards keep their old, wider ``sk-`` match (any case, any 16+ run), and also
# after a URL-encoded ``=``.
_OPENAI_KEY_CARD_RE = re.compile(r"(?i)(?:\b|(?<=%3[Dd]))sk-[A-Za-z0-9_-]{16,}")
# Vendor token prefixes: GitHub, Groq, GitLab, Slack, npm, AWS access key ids.
GITHUB_TOKEN_RE = re.compile(
    r"\b(?:(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{10,}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|npm_[A-Za-z0-9]{30,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16})\b"
)
# #800: generic credential shapes, run after the vendor-specific patterns
# above so their more precise markers win. A JWT is a base64url JSON object
# (``eyJ`` = ``{"``); 10+ chars after the prefix never occurs in prose, and
# the dotted segments are optional so a truncated token still matches.
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*){0,2}")
# ``Authorization: <scheme> <credential>`` / ``Authorization:Bearer <x>``. A
# scheme not listed (``Negotiate``) is a plain word before something that can
# only be a key: 12 letters and digits in a row. A sentence, a date, a path or
# a ticket number after ``authorization:`` stays readable.
AUTHORIZATION_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)"
    r"(?:((?:bearer|basic|token|digest)\s*[:=]?\s*"
    r"|(?:api[-_]?key|ntlm)(?:\s*+[:=]\s*+|\s++)"
    r"|[a-z]{2,15}(?:\s*+[:=])?\s++(?=[^\s\"',;}\]]*?(?<![a-z0-9])"
    r"(?=[a-z]*+[0-9])(?=[0-9]*+[a-z])[a-z0-9]{12})))?"
    r"([^\s\"',;}\]]+)"
)
# #1807: not a credential but Codex Auto-review's own rating, "(risk: low,
# authorization: high): …" (its ``GuardianUserAuthorization`` levels, 0.179.0).
# Only a whole level with its closing bracket.
_CODEX_AUTHORIZATION_LEVEL_RE = re.compile(r"(?:unknown|low|medium|high)\):?")
# A bare ``Bearer <credential>`` (no Authorization prefix).
BEARER_RE = re.compile(r"(?i)\b(bearer(?:\s+|\s*[:=]\s*))([A-Za-z0-9._~+/=-]+)")
# #1599: ``--api-key <value>`` / ``--auth-token <value>`` on a command line.
CLI_FLAG_RE = re.compile(
    r"(?i)(?<![\w-])(--(?:[a-z0-9]+-){0,4}"
    r"(?:api-?key|access-?key|token|secret|password|passwd)\s+)"
    r"([^\s\"'-][^\s\"']*)"
)
# ``api_key=…`` / ``token: …`` / ``client_secret='…'`` / ``"password": "…"``.
# The lookbehind allows an ``_``/``-`` joined prefix (``GROQ_API_KEY=``,
# ``access_token=``) but not a word run into the name, and the name must be
# followed directly by the separator — so ``total_tokens=52000`` and
# ``token_count=3`` never match.
_KEY_NAME_SEP = (
    r"(?i)(?<![A-Za-z0-9])"
    r"(api[-_]?key|access[-_]?key|private[-_]?key"
    r"|(?:access|refresh|id|auth|session)?[-_]?token"
    r"|secret(?:[-_]?(?:access[-_]?)?key)?|password|passwd|pgpassword|mysql_pwd)"
    r"([\"']?\s*([=:])\s*[\"']?)"
)
KEY_VALUE_RE = re.compile(_KEY_NAME_SEP + r"([^\s\"',;&}\])]+)")
# Cards keep their wider value (#1599): ``;``, ``&``, ``)`` and a lone ``[``
# stay inside it, and so does a whole short ``[...]`` marker an earlier pass
# wrote (a URL's ``?a=[REDACTED]``), so no stray ``]`` is left behind.
_KEY_VALUE_CARD_RE = re.compile(
    _KEY_NAME_SEP + r"((?:\[[^\s\[\]]{0,40}\]|[^\s\"',}\]])+)"
)
# The log's by-key rule is the union of ``SECRET_KEY_NAME_RE`` and this
# end-anchored rule for camelCase or any separator (``clientSecret``,
# ``githubToken``, ``Proxy-Authorization``), minus the descriptor keys below,
# known to hold no credential: their values still get the pattern pass.
_CREDENTIAL_KEY_RE = re.compile(
    r"(?:^|[^A-Za-z0-9]|(?<=[a-z0-9])(?=[A-Z]))"
    r"(?i:token|secret|password|passwd|api[_-]?key|private[_-]?key"
    r"|access[_-]?key|credentials?|authorization)$"
)
_BY_KEY_EXEMPT = frozenset(
    {
        "token_source",
        "token_delta_source",
        "token_engine",
        "token_fingerprint",
        "token_len",
        "token_count",
        "credentials_path",
        "credentials_file",
        "private_key_path",
        "resume_token",
    }
)
# #841: credentials in a URL's userinfo (``scheme://user:pass@host``).
# Anchored on ``://`` (no scheme backtracking) and greedy to the LAST ``@``
# before ``/ ? #``, so an unescaped ``@`` inside a password can't leak its
# tail. Quotes, ``<>`` and backslash are excluded so a JSON blob can't be
# spanned. Bounded to 512 chars to stay linear (raise the bound if a longer
# userinfo ever needs masking). The lookahead leaves an already-masked
# ``***@`` (the #679 / voice ``_log_endpoint`` "credentials configured"
# marker) untouched — but only when no further ``@`` follows it in the
# authority, so ``://***@user:pw@host`` is still masked.
URL_USERINFO_RE = re.compile(
    r"://(?!\*\*\*@[^\s/?#\"'<>\\@]*(?:[\s/?#\"'<>\\]|\Z))"
    r"[^\s/?#\"'<>\\]{1,512}@"
)
# #1065: every parameter value in a URL's query string, not only the ones
# whose name ``KEY_VALUE_RE`` knows (``?token=`` was masked, ``&state=`` and
# ``&code=`` were not). A whole URL is matched in one greedy run (bounded
# scheme, the same shape as ``runner._URL_RE``), so the scan stays linear.
URL_RE = re.compile(r"[a-z][a-z0-9+.-]{1,20}://[^\s\"'<>\\]*", re.IGNORECASE)
# #1268 / #1599: a key NAME that holds a credential (``bot_token``,
# ``*_api_key``, ``accessToken``, ``secretAccessKey``, env names like
# ``GITHUB_TOKEN``) — used to mask dict values by key, in logs (minus
# ``_BY_KEY_EXEMPT``) and in ``untether config``. ``max_tokens`` is a count,
# not a match.
SECRET_KEY_NAME_RE = re.compile(
    r"(?i)(?:^|[_-])(?:access|refresh|id|auth|session)?"
    r"(?:token|secret|password|passwd|apikey|credentials?)(?:$|[_-])"
    r"|(?:api|private|access)[_-]?key"
)
_REDACTED = "[REDACTED]"
# Values that are clearly not credentials (``secret=None``, ``token=true``).
_NON_SECRET_VALUES = frozenset({"none", "null", "true", "false", "***"})
# Markers a redactor already wrote: log, card and agy (``[redacted]``).
_MARKERS = ("[REDACTED", "[secret", "[redacted")

_LEVELS: dict[str, int] = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "error": 40,
    "exception": 40,
    "critical": 50,
}

_MIN_LEVEL = _LEVELS["info"]
_PIPELINE_LEVEL_NAME = "debug"

_suppress_below: ContextVar[int | None] = ContextVar(
    "untether_suppress_below", default=None
)
_log_file_handle: TextIO | None = None


def _truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _level_value(value: str | None, *, default: str = "info") -> int:
    if not value:
        return _LEVELS[default]
    level = _LEVELS.get(value.strip().lower())
    return level if level is not None else _LEVELS[default]


def pipeline_log_level() -> str:
    return _PIPELINE_LEVEL_NAME


def log_pipeline(logger: Any, event: str, **fields: Any) -> None:
    if _PIPELINE_LEVEL_NAME == "info":
        logger.info(event, **fields)
    else:
        logger.debug(event, **fields)


def _drop_below_level(
    logger: Any, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    level_value = _LEVELS.get(method_name, 0)
    if level_value < _MIN_LEVEL:
        raise structlog.DropEvent
    suppress = _suppress_below.get()
    if suppress is not None and level_value < suppress:
        raise structlog.DropEvent
    return event_dict


def _looks_like_credential(value: str) -> bool:
    """Heuristic for prose-adjacent matches (``Bearer x``, ``token: x``).

    A real credential has a digit or punctuation, or is long; a short
    all-letter word (``bearer token expired``, ``token: expired``) is prose.
    """
    if value.startswith(_MARKERS):
        return False
    return not (value.isalpha() and len(value) < 16)


def _redact_authorization(match: re.Match[str], marker: str) -> str:
    prefix, scheme, value = match.group(1), match.group(2), match.group(3)
    if value.startswith(_MARKERS):
        return match.group(0)
    # With an explicit scheme the value is a credential by construction;
    # without one (``Authorization: failed``) fall back to the heuristic.
    if scheme is None and (
        not _looks_like_credential(value)
        or _CODEX_AUTHORIZATION_LEVEL_RE.fullmatch(value)
    ):
        return match.group(0)
    return f"{prefix}{scheme or ''}{marker}"


def _redact_flag_or_bearer(match: re.Match[str], marker: str) -> str:
    if not _looks_like_credential(match.group(2)):
        return match.group(0)
    return f"{match.group(1)}{marker}"


def _redact_card_bearer(match: re.Match[str], marker: str) -> str:
    # A card masks any 8+ character bearer value, as it always did.
    value = match.group(2)
    if value.startswith(_MARKERS) or (
        len(value) < 8 and not _looks_like_credential(value)
    ):
        return match.group(0)
    return f"{match.group(1)}{marker}"


def _redact_key_value(match: re.Match[str], marker: str, *, card: bool) -> str:
    name, sep, sep_char, value = match.groups()
    # A count (``input_token=1234``, ``max_token=4096``): digits under a bare
    # ``token`` joined to a word before it. ``token=``, ``auth_token=`` and
    # ``password=`` digits are still masked.
    count = (
        value.isdigit()
        and name.lower() == "token"
        and match.start() > 0
        and match.string[match.start() - 1] in "_-"
    )
    if value.startswith(_MARKERS) or count:
        return match.group(0)
    if card:
        # Cards mask every match, as they always did (#1599).
        return f"{name}{sep}{marker}"
    # ``name=value`` is an assignment; ``name: value`` may be prose.
    if value.lower() in _NON_SECRET_VALUES or (
        sep_char == ":" and not _looks_like_credential(value)
    ):
        return match.group(0)
    return f"{name}{sep}{marker}"


def redact_secrets(text: str, *, marker: str | None = None) -> str:
    """#1599: mask every credential shape in *text* \N{EM DASH} the one
    pattern set shared by the log and card / export redactors. URLs are left
    to the caller (each has its own query policy). ``marker=None`` writes the
    log markers (``[REDACTED_KEY]``, ``bot[REDACTED]``…); any other value
    replaces every secret with that one marker and is the stricter card mode:
    every ``name: value`` / ``name=value`` match is masked (no prose
    heuristic), its value runs to whitespace, a quote, ``,``, ``}`` or ``]``,
    and any 8+ character bearer value is masked."""
    card = marker is not None
    m = marker or _REDACTED
    text = TELEGRAM_TOKEN_RE.sub(f"bot{m}" if marker is None else m, text)
    bare = _TELEGRAM_BARE_CARD_RE if card else TELEGRAM_BARE_TOKEN_RE
    text = bare.sub(marker or "[REDACTED_TOKEN]", text)
    text = (_OPENAI_KEY_CARD_RE if card else OPENAI_KEY_RE).sub(
        marker or "[REDACTED_KEY]", text
    )
    text = GITHUB_TOKEN_RE.sub(marker or "[REDACTED_TOKEN]", text)
    # #800: generic shapes — MCP header tokens and JWTs in process cmdlines,
    # ``key=value`` credentials in URLs / stderr excerpts.
    text = JWT_RE.sub(marker or "[REDACTED_JWT]", text)
    text = AUTHORIZATION_RE.sub(lambda x: _redact_authorization(x, m), text)
    bearer = _redact_card_bearer if card else _redact_flag_or_bearer
    text = BEARER_RE.sub(lambda x: bearer(x, m), text)
    text = CLI_FLAG_RE.sub(lambda x: _redact_flag_or_bearer(x, m), text)
    pairs = _KEY_VALUE_CARD_RE if card else KEY_VALUE_RE
    return pairs.sub(lambda x: _redact_key_value(x, m, card=card), text)


def _redact_query_value(value: str) -> str:
    # Kept: empty / already-masked values, counts and short flags
    # (``page=2``, ``x=1``) — never long enough to be a credential.
    if (
        len(value) < 4
        or value.isdigit()
        or value.startswith("[REDACTED")
        or value.lower() in _NON_SECRET_VALUES
    ):
        return value
    return _REDACTED


def _redact_url_query(match: re.Match[str]) -> str:
    url = match.group(0)
    start = url.find("?")
    if start < 0:
        return url
    end = url.find("#", start)
    if end < 0:
        end = len(url)
    # Split, not a regex: a long query with no ``=`` must stay linear.
    params = []
    for param in url[start + 1 : end].split("&"):
        name, sep, value = param.partition("=")
        params.append(f"{name}{sep}{_redact_query_value(value)}" if sep else param)
    return f"{url[: start + 1]}{'&'.join(params)}{url[end:]}"


def _redact_text(value: str) -> str:
    redacted = value
    # #841: URL userinfo first, so a token used as the username becomes one
    # marker. Cheap prefilter: most log strings carry no URL.
    if "://" in redacted:
        redacted = URL_USERINFO_RE.sub("://[REDACTED]@", redacted)
        if "?" in redacted:
            redacted = URL_RE.sub(_redact_url_query, redacted)
    return redact_secrets(redacted)


def _secret_by_key(key: Any, value: Any) -> bool:
    """#1599: a string under a credential-named key (``{"api_key": "x"}``)
    is masked whole, whatever its shape."""
    if not isinstance(key, str) or not isinstance(value, (str, bytes, bytearray)):
        return False
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    return bool(
        value
        and key.lower() not in _BY_KEY_EXEMPT
        and (SECRET_KEY_NAME_RE.search(key) or _CREDENTIAL_KEY_RE.search(key))
        and not value.startswith(_MARKERS)
        and value.lower() not in _NON_SECRET_VALUES
        and not value.isdigit()
    )


def _redact_value(value: Any, memo: dict[int, Any]) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, (bytes, bytearray)):
        return _redact_text(value.decode("utf-8", errors="replace"))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    obj_id = id(value)
    if obj_id in memo:
        return memo[obj_id]
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        memo[obj_id] = redacted
        for key, val in value.items():
            redacted[key] = (
                _REDACTED if _secret_by_key(key, val) else _redact_value(val, memo)
            )
        return redacted
    if isinstance(value, list):
        redacted_list: list[Any] = []
        memo[obj_id] = redacted_list
        redacted_list.extend(_redact_value(item, memo) for item in value)
        return redacted_list
    if isinstance(value, tuple):
        redacted_tuple: list[Any] = []
        memo[obj_id] = redacted_tuple
        redacted_tuple.extend(_redact_value(item, memo) for item in value)
        return tuple(redacted_tuple)
    if isinstance(value, (set, frozenset)):
        redacted_set: set[Any] = set()
        memo[obj_id] = redacted_set
        redacted_set.update(_redact_value(item, memo) for item in value)
        return redacted_set if isinstance(value, set) else frozenset(redacted_set)
    # #1599: any other object is rendered as text later (``str()`` in both
    # renderers) — redact that text, and keep the object when it is clean.
    try:
        text = str(value)
    except Exception:  # noqa: BLE001
        return value
    redacted_text = _redact_text(text)
    return value if redacted_text == text else redacted_text


def _redact_event_dict(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    return _redact_value(event_dict, memo={})


def _file_sink(
    logger: Any, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    if _log_file_handle is None:
        return event_dict
    try:
        payload = structlog.processors.JSONRenderer(default=str)(
            logger, method_name, dict(event_dict)
        )
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        _log_file_handle.write(payload + "\n")
        _log_file_handle.flush()
    except Exception:  # noqa: BLE001
        return event_dict
    return event_dict


def _indent_exception(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """#1579: indent console traceback lines, so an exception message can't
    put a line of its own on stdout (such as a forged ``approval.ingress``)."""
    exc = event_dict.get("exception")
    if isinstance(exc, str):
        event_dict["exception"] = exc.replace("\n", "\n    ")
    return event_dict


def _add_logger_name(
    logger: Any, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    if "logger" in event_dict:
        return event_dict
    name = event_dict.pop("logger_name", None)
    if isinstance(name, str) and name:
        event_dict["logger"] = name
        return event_dict
    fallback = getattr(logger, "name", None)
    if isinstance(fallback, str) and fallback:
        event_dict["logger"] = fallback
    return event_dict


def get_logger(name: str | None = None) -> Any:
    if name:
        return structlog.get_logger(logger_name=name)
    return structlog.get_logger()


def bind_run_context(**fields: Any) -> None:
    structlog.contextvars.bind_contextvars(**fields)


def clear_context() -> None:
    structlog.contextvars.clear_contextvars()


class SafeWriter(io.TextIOBase):
    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._closed = False

    def write(self, message: str) -> int:
        if self._closed:
            return 0
        try:
            return self._stream.write(message)
        except (BrokenPipeError, ValueError):
            self._close()
            return 0
        except OSError as exc:
            if exc.errno == errno.EPIPE:
                self._close()
                return 0
            raise

    def flush(self) -> None:
        if self._closed:
            return
        try:
            self._stream.flush()
        except (BrokenPipeError, ValueError):
            self._close()
        except OSError as exc:
            if exc.errno == errno.EPIPE:
                self._close()
                return
            raise

    def isatty(self) -> bool:
        isatty = getattr(self._stream, "isatty", None)
        return bool(isatty()) if callable(isatty) else False

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stream.close()
        except Exception:  # noqa: BLE001
            return


def setup_logging(
    *, debug: bool = False, cache_logger_on_first_use: bool = False
) -> None:
    global _MIN_LEVEL, _PIPELINE_LEVEL_NAME
    global _log_file_handle

    level_name = os.environ.get("TAKOPI_LOG_LEVEL")
    if debug:
        level_name = "debug"
    _MIN_LEVEL = _level_value(level_name, default="info")

    trace_pipeline = _truthy(os.environ.get("TAKOPI_TRACE_PIPELINE"))
    _PIPELINE_LEVEL_NAME = "info" if trace_pipeline else "debug"

    format_value = os.environ.get("TAKOPI_LOG_FORMAT", "console").strip().lower()
    color_override = os.environ.get("TAKOPI_LOG_COLOR")
    is_tty = sys.stdout.isatty() if color_override is None else _truthy(color_override)
    if format_value == "json":
        renderer: Any = structlog.processors.JSONRenderer(default=str)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=is_tty)

    safe_stream = cast(TextIO, SafeWriter(sys.stdout))
    log_file = os.environ.get("TAKOPI_LOG_FILE")
    if _log_file_handle is not None:
        try:
            _log_file_handle.close()
        except Exception:  # noqa: BLE001
            _log_file_handle = None
        else:
            _log_file_handle = None
    if log_file:
        try:
            _log_file_handle = open(  # noqa: SIM115
                log_file, "a", encoding="utf-8"
            )
        except OSError:
            _log_file_handle = None

    processors = cast(
        list[Processor],
        [
            _drop_below_level,
            structlog.contextvars.merge_contextvars,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            _add_logger_name,
        ],
    )
    # #1579: format tracebacks in both modes, before redaction, so their text
    # is redacted and the console renderer never prints frame locals.
    processors.append(structlog.processors.format_exc_info)
    if format_value != "json":
        processors.append(_indent_exception)
    processors.extend(
        cast(
            list[Processor],
            [
                _redact_event_dict,
                _file_sink,
                cast(Processor, renderer),
            ],
        )
    )

    structlog.configure(
        processors=processors,
        logger_factory=structlog.PrintLoggerFactory(file=safe_stream),
        cache_logger_on_first_use=cache_logger_on_first_use,
    )


@contextmanager
def suppress_logs(level: str = "warning"):
    token = _suppress_below.set(_level_value(level, default="warning"))
    try:
        yield
    finally:
        _suppress_below.reset(token)
