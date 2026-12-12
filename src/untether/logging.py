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

TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
TELEGRAM_BARE_TOKEN_RE = re.compile(r"\b\d+:[A-Za-z0-9_-]{10,}\b")
# Common API key patterns (OpenAI, GitHub, generic bearer tokens).
# #213: sk-proj-... is the project-key variant; underscore/hyphen permitted
# (so the generic sk- pattern with [A-Za-z0-9] alone misses them). Match
# project keys first so the generic OPENAI_KEY_RE doesn't partially redact.
OPENAI_PROJECT_KEY_RE = re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}\b")
OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")
GITHUB_TOKEN_RE = re.compile(r"\b(ghp_|ghs_|gho_|github_pat_)[A-Za-z0-9_]{10,}\b")
# #800: generic credential shapes, run after the vendor-specific patterns
# above so their more precise markers win. A JWT is a base64url JSON object
# (``eyJ`` = ``{"``); 10+ chars after the prefix never occurs in prose, and
# the dotted segments are optional so a truncated token still matches.
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*){0,2}")
# ``Authorization: <scheme> <credential>`` / ``Authorization:Bearer <x>``.
AUTHORIZATION_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)"
    r"(?:((?:bearer|basic|token|digest)\s*[:=]?\s*))?"
    r"([^\s\"',;}\]]+)"
)
# A bare ``Bearer <credential>`` (no Authorization prefix).
BEARER_RE = re.compile(r"(?i)\b(bearer(?:\s+|\s*[:=]\s*))([A-Za-z0-9._~+/=-]+)")
# ``api_key=…`` / ``token: …`` / ``client_secret='…'`` / ``"password": "…"``.
# The lookbehind allows an ``_``/``-`` joined prefix (``GROQ_API_KEY=``,
# ``access_token=``) but not a word run into the name, and the name must be
# followed directly by the separator — so ``total_tokens=52000`` and
# ``token_count=3`` never match.
KEY_VALUE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(api[-_]?key|token|secret|password|passwd)"
    r"([\"']?\s*([=:])\s*[\"']?)"
    r"([^\s\"',;&}\])]+)"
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
_REDACTED = "[REDACTED]"
# Values that are clearly not credentials (``secret=None``, ``token=true``).
_NON_SECRET_VALUES = frozenset({"none", "null", "true", "false", "***"})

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
    if value.startswith("[REDACTED"):
        return False
    return not (value.isalpha() and len(value) < 16)


def _redact_authorization(match: re.Match[str]) -> str:
    prefix, scheme, value = match.group(1), match.group(2), match.group(3)
    if value.startswith("[REDACTED"):
        return match.group(0)
    # With an explicit scheme the value is a credential by construction;
    # without one (``Authorization: failed``) fall back to the heuristic.
    if scheme is None and not _looks_like_credential(value):
        return match.group(0)
    return f"{prefix}{scheme or ''}{_REDACTED}"


def _redact_bearer(match: re.Match[str]) -> str:
    if not _looks_like_credential(match.group(2)):
        return match.group(0)
    return f"{match.group(1)}{_REDACTED}"


def _redact_key_value(match: re.Match[str]) -> str:
    name, sep, sep_char, value = match.groups()
    lowered = value.lower()
    if (
        value.startswith("[REDACTED")
        or lowered in _NON_SECRET_VALUES
        or value.isdigit()  # ``max_token=4096`` is a count, not a secret
    ):
        return match.group(0)
    # ``name=value`` is an assignment; ``name: value`` may be prose.
    if sep_char == ":" and not _looks_like_credential(value):
        return match.group(0)
    return f"{name}{sep}{_REDACTED}"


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
    redacted = TELEGRAM_TOKEN_RE.sub("bot[REDACTED]", redacted)
    redacted = TELEGRAM_BARE_TOKEN_RE.sub("[REDACTED_TOKEN]", redacted)
    redacted = OPENAI_PROJECT_KEY_RE.sub("[REDACTED_KEY]", redacted)
    redacted = OPENAI_KEY_RE.sub("[REDACTED_KEY]", redacted)
    redacted = GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", redacted)
    # #800: generic shapes — MCP header tokens and JWTs in process cmdlines,
    # ``key=value`` credentials in URLs / stderr excerpts.
    redacted = JWT_RE.sub("[REDACTED_JWT]", redacted)
    redacted = AUTHORIZATION_RE.sub(_redact_authorization, redacted)
    redacted = BEARER_RE.sub(_redact_bearer, redacted)
    return KEY_VALUE_RE.sub(_redact_key_value, redacted)


def _redact_value(value: Any, memo: dict[int, Any]) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, (bytes, bytearray)):
        return _redact_text(value.decode("utf-8", errors="replace"))
    obj_id = id(value)
    if obj_id in memo:
        return memo[obj_id]
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        memo[obj_id] = redacted
        for key, val in value.items():
            redacted[key] = _redact_value(val, memo)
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
    if isinstance(value, set):
        redacted_set: set[Any] = set()
        memo[obj_id] = redacted_set
        redacted_set.update(_redact_value(item, memo) for item in value)
        return redacted_set
    return value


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
