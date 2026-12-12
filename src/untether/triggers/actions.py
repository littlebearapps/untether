"""Non-agent webhook actions: file_write, http_forward, notify_only.

See https://github.com/littlebearapps/untether/issues/277
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

import anyio
import httpx

from ..antigravity.gate_policy import (
    _PROTECTED_DIR_NAMES,
    _PROTECTED_DIR_PAIRS,
    _PROTECTED_FILE_NAMES,
)
from ..logging import get_logger
from ..settings import TelegramFilesSettings
from ..telegram.files import deny_reason as _files_deny_reason
from .settings import WebhookConfig
from .ssrf import SSRFError, clamp_timeout, validate_url_with_dns
from .templating import render_path_template, render_template_fields

logger = get_logger(__name__)

# Deny globs for trigger file access (``file_write``, multipart uploads and the
# cron ``file_read`` fetch). #906: these are the ``[transports.telegram.files]
# deny_globs`` defaults, taken from the one place they are defined — a private
# five-entry copy here let ``.env.local``, ``*.key``, ``id_rsa`` and ``.netrc``
# through.
_DENY_GLOBS: tuple[str, ...] = tuple(TelegramFilesSettings().deny_globs)

# #1584: file actions WRITE to a path the payload can steer, so on top of the
# secrets above they refuse files that run code or configure an agent on a
# later run: the agy gate's protected names (one source, so the two lists
# can't drift) plus host-level files a webhook could reach outside a project.
# Lower-cased and matched against the lower-cased path, so ``Claude.md`` on a
# case-insensitive filesystem (macOS APFS) is caught too.
_WRITE_DENY_GLOBS: tuple[str, ...] = tuple(
    glob.casefold()
    for glob in (
        *_DENY_GLOBS,
        *(f"**/{name}/**" for name in sorted(_PROTECTED_DIR_NAMES)),
        *(f"**/{a}/{b}/**" for a, b in sorted(_PROTECTED_DIR_PAIRS)),
        *(f"**/{name}" for name in sorted(_PROTECTED_FILE_NAMES)),
        # Untether's own config (~/.untether, ~/.untether-dev, ...).
        "**/.untether*/**",
        "**/untether.toml",
        # Engine and git config in the home directory.
        "**/.claude.json",
        "**/.gitconfig",
        "**/.config/git/**",
        "**/.config/amp/**",
        "**/.githooks/**",
        # Shell start-up files, user services and autostart.
        "**/.bashrc",
        "**/.bash_profile",
        "**/.bash_login",
        "**/.bash_logout",
        "**/.profile",
        "**/.zshrc",
        "**/.zshenv",
        "**/.zprofile",
        "**/.zlogin",
        "**/.zlogout",
        "**/.config/fish/**",
        "**/.config/systemd/**",
        "**/.config/autostart/**",
        "**/.local/share/systemd/user/**",
        "**/.config/environment.d/**",
        "**/.config/opencode/plugin/**",
        "**/.config/direnv/**",
        "**/.local/bin/**",
    )
)

# Maximum file size for file_write action (50 MB).
_MAX_FILE_BYTES: int = 50 * 1024 * 1024

# Maximum directory creation depth.
_MAX_PATH_DEPTH: int = 15

# http_forward defaults.
_FORWARD_TIMEOUT: int = 15
_FORWARD_MAX_RETRIES: int = 3


def _deny_reason(path: Path) -> str | None:
    """Check whether *path* matches a deny glob.

    Uses the shared ``telegram.files.deny_reason`` (#831): any ``.git``
    component (case-insensitive) is denied, and ``**`` is recursive, so
    ``/proj/.git/objects/ab/cd`` and ``~/.ssh/a/b`` are caught at any depth.
    ``PurePosixPath.match`` alone treated ``**`` as a single segment.
    """
    return _files_deny_reason(path, _DENY_GLOBS)


def _write_deny_reason(path: Path) -> str | None:
    """Deny check for file-action WRITES (#1584): secrets + code/agent config."""
    return _files_deny_reason(Path(str(path).casefold()), _WRITE_DENY_GLOBS)


class _WriteRefused(Exception):
    """A file-action write refused before touching the disk (#1584).

    ``reason`` names no path, so it is safe to send to a webhook caller;
    ``str(exc)`` adds the path, for logs and the operator's notice.
    """

    def __init__(self, reason: str, path: Path) -> None:
        self.reason = reason
        super().__init__(f"{reason}: {path}")


def _write_atomic(target: Path, data: bytes, on_conflict: str, prefix: str) -> Path:
    """Apply *on_conflict*, then write *data* to *target* atomically.

    Shared by ``file_write`` and multipart uploads (#1584: the upload path
    skipped ``on_conflict``). Returns the path written. Raises
    ``_WriteRefused`` (directory target, ``on_conflict = "error"``) or
    ``OSError``; the temp file is removed on any failure.
    """
    if target.is_dir():
        raise _WriteRefused("target is a directory", target)
    if target.exists():
        if on_conflict == "error":
            raise _WriteRefused("file already exists", target)
        if on_conflict == "append_timestamp":
            # Nanosecond resolution + collision probe so two requests in the
            # same second/millisecond don't clobber each other (the entire
            # point of append_timestamp). #309 CodeRabbit feedback.
            stem = target.stem
            suffix = target.suffix
            ts_ns = time.time_ns()
            candidate = target.parent / f"{stem}_{ts_ns}{suffix}"
            probe = 0
            while candidate.exists():
                probe += 1
                candidate = target.parent / f"{stem}_{ts_ns}_{probe}{suffix}"
            target = candidate

    temp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", delete=False, dir=target.parent, prefix=prefix
        ) as handle:
            temp_name = handle.name
            handle.write(data)
        Path(temp_name).replace(target)
    except OSError:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)
        raise
    return target


def _resolve_file_path(raw_path: str) -> Path | None:
    """Expand and validate a file path from webhook config.

    Supports ``~`` expansion.  Rejects paths with ``..`` traversal.
    Returns the resolved absolute path or ``None`` on rejection.
    """
    expanded = Path(raw_path).expanduser()
    resolved = expanded.resolve(strict=False)

    # Block traversal via symlinks: the resolved path must start with
    # the expanded parent to prevent escaping.
    if ".." in Path(raw_path).parts:
        return None

    return resolved


async def execute_file_write(
    webhook: WebhookConfig,
    payload: dict[str, Any],
    raw_body: bytes,
    saved_path: str | None = None,
) -> tuple[bool, str]:
    """Write the payload body to the configured file path.

    *saved_path* is set by the server when a multipart upload already saved
    the file; it is never read from the payload (#1584: a JSON body could
    claim a ``file.saved_path`` and report a write that never happened).

    Returns ``(success, message)`` tuple.
    """
    assert webhook.file_path is not None  # validated by config model

    # Multipart short-circuit (#280): when a file part was already saved
    # via the multipart parser, skip the raw-body write — otherwise we
    # end up with the full MIME envelope written to ``file_path`` in
    # addition to the extracted file at ``file_destination``.
    if saved_path:
        logger.info(
            "triggers.action.file_write.multipart_short_circuit",
            path=saved_path,
            webhook_id=webhook.id,
        )
        return True, f"written to {saved_path}"

    # Render template variables in file_path.
    rendered_path = render_path_template(webhook.file_path, payload)
    if rendered_path is None:
        logger.warning(
            "triggers.action.file_write.path_rejected", webhook_id=webhook.id
        )
        return False, "file_write rejected: a payload value in file_path contains '/'"
    target = _resolve_file_path(rendered_path)
    if target is None:
        msg = f"file_write rejected: path traversal in {rendered_path!r}"
        logger.warning("triggers.action.file_write.path_rejected", path=rendered_path)
        return False, msg

    # Deny-glob check on the resolved path.
    reason = _write_deny_reason(target)
    if reason is not None:
        msg = f"file_write rejected: path matches deny glob {reason!r}"
        logger.warning(
            "triggers.action.file_write.denied",
            path=str(target),
            deny_glob=reason,
        )
        return False, msg

    # Path depth check.
    if len(target.parts) > _MAX_PATH_DEPTH:
        msg = f"file_write rejected: path too deep ({len(target.parts)} levels)"
        logger.warning("triggers.action.file_write.too_deep", path=str(target))
        return False, msg

    # Size check.
    if len(raw_body) > _MAX_FILE_BYTES:
        msg = f"file_write rejected: payload too large ({len(raw_body)} bytes)"
        logger.warning(
            "triggers.action.file_write.too_large",
            size=len(raw_body),
            max_size=_MAX_FILE_BYTES,
        )
        return False, msg

    try:
        target = _write_atomic(
            target, raw_body, webhook.on_conflict, ".untether-trigger-"
        )
    except _WriteRefused as exc:
        logger.warning(
            "triggers.action.file_write.refused", path=str(target), reason=str(exc)
        )
        return False, f"file_write rejected: {exc}"
    except OSError as exc:
        msg = f"file_write failed: {exc}"
        logger.error(
            "triggers.action.file_write.error", path=str(target), error=str(exc)
        )
        return False, msg

    logger.info(
        "triggers.action.file_write.ok",
        path=str(target),
        size=len(raw_body),
        webhook_id=webhook.id,
    )
    return True, f"written to {target}"


async def execute_http_forward(
    webhook: WebhookConfig,
    payload: dict[str, Any],
    raw_body: bytes,
) -> tuple[bool, str]:
    """Forward the payload to the configured URL.

    Returns ``(success, message)`` tuple.
    """
    assert webhook.forward_url is not None  # validated by config model

    # Render template variables in forward_url and headers.
    rendered_url = render_template_fields(webhook.forward_url, payload)
    rendered_headers: dict[str, str] = {}
    if webhook.forward_headers:
        for key, value in webhook.forward_headers.items():
            rendered_value = render_template_fields(value, payload)
            # Reject header values with newlines/control chars.
            if any(c in rendered_value for c in ("\r", "\n", "\x00")):
                msg = (
                    f"http_forward rejected: header {key!r} contains control characters"
                )
                logger.warning(
                    "triggers.action.http_forward.header_injection",
                    header=key,
                    webhook_id=webhook.id,
                )
                return False, msg
            rendered_headers[key] = rendered_value

    # SSRF validation.
    try:
        await validate_url_with_dns(rendered_url)
    except SSRFError as exc:
        msg = f"http_forward blocked: {exc}"
        logger.warning(
            "triggers.action.http_forward.ssrf_blocked",
            url=rendered_url,
            error=str(exc),
            webhook_id=webhook.id,
        )
        return False, msg

    # Forward with retries on 5xx.
    timeout = clamp_timeout(_FORWARD_TIMEOUT)
    method = webhook.forward_method
    last_error = ""

    for attempt in range(1, _FORWARD_MAX_RETRIES + 1):
        try:
            # #1587: a whole-attempt deadline (httpx's timeout is per phase),
            # and the response body is never read: only its status matters.
            with anyio.fail_after(timeout):
                async with (
                    httpx.AsyncClient(timeout=timeout) as client,
                    client.stream(
                        method,
                        rendered_url,
                        content=raw_body,
                        headers={
                            "Content-Type": "application/json",
                            **rendered_headers,
                        },
                        follow_redirects=False,
                    ) as resp,
                ):
                    pass  # closing the stream discards the body unread
            if resp.status_code < 500:
                if resp.status_code < 400:
                    logger.info(
                        "triggers.action.http_forward.ok",
                        url=rendered_url,
                        status=resp.status_code,
                        webhook_id=webhook.id,
                    )
                    return True, f"forwarded ({resp.status_code})"
                # 4xx — don't retry.
                msg = f"http_forward failed: {resp.status_code}"
                logger.warning(
                    "triggers.action.http_forward.client_error",
                    url=rendered_url,
                    status=resp.status_code,
                    webhook_id=webhook.id,
                )
                return False, msg

            # 5xx — retry with backoff.
            last_error = f"http_forward: server error {resp.status_code}"
            logger.warning(
                "triggers.action.http_forward.retry",
                url=rendered_url,
                status=resp.status_code,
                attempt=attempt,
                webhook_id=webhook.id,
            )
            if attempt < _FORWARD_MAX_RETRIES:
                await anyio.sleep(2**attempt)  # 2, 4 seconds

        except (httpx.ConnectError, httpx.TimeoutException, TimeoutError) as exc:
            last_error = f"http_forward: {str(exc) or f'no complete response within {timeout:g}s'}"
            logger.warning(
                "triggers.action.http_forward.retry",
                url=rendered_url,
                error=str(exc),
                attempt=attempt,
                webhook_id=webhook.id,
            )
            if attempt < _FORWARD_MAX_RETRIES:
                await anyio.sleep(2**attempt)

    logger.error(
        "triggers.action.http_forward.exhausted",
        url=rendered_url,
        webhook_id=webhook.id,
    )
    return False, last_error


def execute_notify_message(
    webhook: WebhookConfig,
    payload: dict[str, Any],
) -> str:
    """Render the notification message template.

    Returns the rendered message text.
    """
    assert webhook.message_template is not None  # validated by config model
    return render_template_fields(webhook.message_template, payload)
