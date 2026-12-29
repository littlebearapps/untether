from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol, TypeVar

import anyio
import httpx
import msgspec

from ..logging import get_logger
from ..transport import current_message_kind
from .api_models import Chat, ChatMember, File, ForumTopic, Message, Update, User

logger = get_logger(__name__)

# #1207: how a failed ``sendMessage`` failed (see ``HttpBotClient._send_outcome``).
SendOutcome = Literal["resendable", "unknown", "failed"]

_BOT_TOKEN_RE = re.compile(r"/bot[^/]+/")


def _safe_url(url: object) -> str:
    """Sanitise a Telegram Bot API URL for logging (strip bot token)."""
    return _BOT_TOKEN_RE.sub("/bot***/", str(url))


# #746: known-benign editMessage*/deleteMessage rejections. Telegram's
# error_code is "subject to change" (Bot API docs) and all of these are HTTP
# 400, so match the description — case-insensitively, as a substring
# (aiogram-2 style). Strings from tdlib/telegram-bot-api Client.cpp @ e3e9dd8;
# see docs/findings/2026-09-30-telegram-benign-400s-and-stt-prompt.md (Track D).
# A reworded string falls back to ERROR ``telegram.http_error`` (loud, safe).
_BENIGN_REJECTIONS: tuple[tuple[str, str], ...] = (
    ("message is not modified", "not_modified"),
    ("message to edit not found", "target_gone"),
    ("message to delete not found", "target_gone"),
    ("message can't be edited", "not_editable"),
    ("message can't be deleted", "not_deletable"),  # also "... for everyone"
)
# MESSAGE_ID_INVALID is deliberately absent: it is the signature of a wrong id
# (an Untether bug), not a vanished message. It stays ERROR.

# #746: a flood of benign rejections is still worth a WARNING (a wrong-id or
# routing bug, or a stuck render loop, would otherwise leave only INFO lines).
# Message calls (send/edit/delete/answer) get a short timeout: one dead
# pooled connection (e.g. a stalled IPv6 flow to api.telegram.org) otherwise
# blocks the chat's outbox for the full bulk timeout (rc15 integration
# finding: 120 s freezes, lost and duplicated finals). Uploads, downloads and
# getUpdates keep their own, longer timeouts.
_MESSAGE_TIMEOUT_S = 30.0
_CONNECT_TIMEOUT_S = 10.0
# Never sent: safe to repeat for any method.
_UNSENT_ERRORS: tuple[type[httpx.HTTPError], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    # #1910: only raised while the proxy sets up the connection (its answer to
    # CONNECT, or the SOCKS handshake), before the request is written.
    httpx.ProxyError,
)
# May have reached Telegram: repeat only where a duplicate is harmless.
_IDEMPOTENT_METHODS = frozenset(
    {
        "editMessageText",
        "editMessageReplyMarkup",
        "deleteMessage",
        "answerCallbackQuery",
    }
)
_IDEMPOTENT_RETRY_ERRORS: tuple[type[httpx.HTTPError], ...] = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
)

_BENIGN_BURST_THRESHOLD = 5  # rejections of one (method, reason_class) ...
_BENIGN_BURST_WINDOW_S = 60.0  # ... within this many seconds

# #1111: a 5xx or transport error on getUpdates is transient — the poll loop
# retries and nothing user-visible is lost — so it logs WARNING, and ONE ERROR
# once polling has gone this long without a success. Telegram blips of ~80 s
# (a few 502s, then one hung long-poll) recover on their own.
_POLL_OUTAGE_ERROR_AFTER_S = 120.0


TOPIC_NOT_MODIFIED = "TOPIC_NOT_MODIFIED"  # it has that name already


def classify_benign_rejection(
    method: str, description: object, message_id: object
) -> str | None:
    """#746: the benign reason class for a rejected edit/delete, else ``None``.

    ``message_id`` is the id Untether *sent* (the request payload). A missing,
    non-int or non-positive id is an Untether bug, never a benign race
    (Telegram's "not found" also fires for ``message_id <= 0``), so it never
    classifies. ``bool`` is excluded explicitly.
    """
    if not isinstance(description, str) or not description:
        return None
    if method == "editForumTopic" and TOPIC_NOT_MODIFIED in description:
        return "not_modified"
    if not (method.startswith("editMessage") or method == "deleteMessage"):
        return None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        return None
    if message_id <= 0:
        return None
    text = description.lower()
    for needle, reason_class in _BENIGN_REJECTIONS:
        if needle in text:
            return reason_class
    return None


def _payload_target(request_payload: Any) -> tuple[Any, Any]:
    """#823: the ``(chat_id, message_id)`` a request targeted, for error logs.

    Works for both JSON and multipart (``data=``) payloads; anything that
    isn't a dict (or a method with no chat, e.g. ``getUpdates``) yields
    ``(None, None)``.
    """
    if not isinstance(request_payload, dict):
        return None, None
    return request_payload.get("chat_id"), request_payload.get("message_id")


def _error_description(resp: httpx.Response) -> str | None:
    """The Bot API ``description`` of an error response, if it parses."""
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(payload, dict):
        description = payload.get("description")
        if isinstance(description, str):
            return description
    return None


T = TypeVar("T")


class RetryAfter(Exception):
    def __init__(self, retry_after: float, description: str | None = None) -> None:
        super().__init__(description or f"retry after {retry_after}")
        self.retry_after = float(retry_after)
        self.description = description


class TelegramRetryAfter(RetryAfter):
    pass


# #1365: getFile and file downloads are reads, so a transient failure (a
# network error or an HTTP 5xx) is tried again: three tries, 1 s then 3 s
# apart. A 429 is waited out by TelegramClient as before.
_READ_RETRY_DELAYS_S = (1.0, 3.0)


class _TransientRead(Exception):
    """A read that failed in a way worth repeating; never leaves the client."""


def retry_after_from_payload(payload: dict[str, Any]) -> float | None:
    params = payload.get("parameters")
    if isinstance(params, dict):
        retry_after = params.get("retry_after")
        if isinstance(retry_after, (int, float)):
            return float(retry_after)
    return None


class BotClient(Protocol):
    async def close(self) -> None: ...

    async def get_updates(
        self,
        offset: int | None,
        timeout_s: int = 50,
        allowed_updates: list[str] | None = None,
    ) -> list[Update] | None: ...

    async def get_file(self, file_id: str) -> File | None: ...

    async def download_file(self, file_path: str) -> bytes | None: ...

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        disable_notification: bool | None = False,
        message_thread_id: int | None = None,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        replace_message_id: int | None = None,
        wait: bool = True,
        on_failure: Callable[[SendOutcome], None] | None = None,
    ) -> Message | None: ...

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
        disable_notification: bool | None = False,
        caption: str | None = None,
    ) -> Message | None: ...

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        wait: bool = True,
    ) -> Message | None: ...

    async def delete_message(
        self,
        chat_id: int,
        message_id: int,
    ) -> bool: ...

    async def set_my_commands(
        self,
        commands: list[dict[str, Any]],
        *,
        scope: dict[str, Any] | None = None,
        language_code: str | None = None,
    ) -> bool: ...

    async def get_me(self) -> User | None: ...

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool | None = None,
    ) -> bool: ...

    async def get_chat(self, chat_id: int) -> Chat | None: ...

    async def get_chat_member(
        self, chat_id: int, user_id: int
    ) -> ChatMember | None: ...

    async def create_forum_topic(
        self,
        chat_id: int,
        name: str,
    ) -> ForumTopic | None: ...

    async def edit_forum_topic(
        self,
        chat_id: int,
        message_thread_id: int,
        name: str,
    ) -> bool: ...


class HttpBotClient:
    def __init__(
        self,
        token: str,
        *,
        timeout_s: float = 30,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not token:
            raise ValueError("Telegram token is empty")
        self._base = f"https://api.telegram.org/bot{token}"
        self._file_base = f"https://api.telegram.org/file/bot{token}"
        self._bulk_timeout_s = timeout_s
        self._http_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                min(timeout_s, _MESSAGE_TIMEOUT_S),
                connect=min(timeout_s, _CONNECT_TIMEOUT_S),
            )
        )
        self._owns_http_client = http_client is None
        # #598: last failure reason per (method, chat_id, message_id). The
        # queued call chain returns bare ``None`` on failure, so upper
        # layers (e.g. ``transport.edit.failed``) previously could not say
        # WHY an edit failed — the Telegram description was only visible in
        # a separate, uncorrelated ``telegram.api_error`` line. Bounded
        # insertion-ordered dict; entries are popped on read.
        self._last_api_errors: dict[tuple[str, Any, Any], str] = {}
        # #1029: chats whose latest ``sendMessage`` has an unknown outcome.
        self._unconfirmed_sends: set[Any] = set()
        # #1207: chats whose latest ``sendMessage`` certainly failed in a way
        # worth repeating (never sent, or an HTTP 5xx).
        self._resendable_sends: set[Any] = set()
        # #746: sliding window of benign rejections per (method, reason_class)
        # and the time of the last burst WARNING per key.
        self._clock = clock
        self._benign_hits: dict[tuple[str, str], deque[tuple[float, Any, Any]]] = {}
        self._benign_burst_warned_at: dict[tuple[str, str], float] = {}
        # #1111: the current run of transient getUpdates failures.
        self._poll_failures = 0
        self._poll_failing_since: float | None = None
        self._poll_outage_escalated = False

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    def _record_api_error(
        self,
        method: str,
        request_payload: Any,
        description: str,
    ) -> None:
        """#598: remember why a request failed, keyed for later correlation."""
        chat_id, message_id = _payload_target(request_payload)
        self._last_api_errors[(method, chat_id, message_id)] = description
        while len(self._last_api_errors) > 64:
            self._last_api_errors.pop(next(iter(self._last_api_errors)))

    def pop_unconfirmed_send(self, chat_id: Any) -> bool:
        """#1029: True once if the last ``sendMessage`` to ``chat_id`` failed
        in a way that leaves its delivery unknown (see ``_request``)."""
        if chat_id in self._unconfirmed_sends:
            self._unconfirmed_sends.discard(chat_id)
            return True
        return False

    def _send_outcome(self, chat_id: Any) -> SendOutcome:
        """#1207: how the ``sendMessage`` that just failed failed. Read at
        once, in the same task and with no await since ``_request``, so no
        other send to the chat can have changed it. ``resendable``: never sent,
        or an HTTP 5xx (D1: a rare duplicate after a 5xx beats a lost answer);
        ``unknown``: it may have arrived (#1029); ``failed``: refused (4xx) or
        anything else. Timeouts are never resendable."""
        if chat_id in self._resendable_sends:
            return "resendable"
        if chat_id in self._unconfirmed_sends:
            return "unknown"
        return "failed"

    def _note_resendable_send(self, method: str, request_payload: Any) -> None:
        chat_id = _payload_target(request_payload)[0]
        if method != "sendMessage" or chat_id is None:
            return
        self._resendable_sends.add(chat_id)
        while len(self._resendable_sends) > 64:
            self._resendable_sends.pop()

    def pop_last_api_error(
        self, method: str, chat_id: Any, message_id: Any
    ) -> str | None:
        """#598: fetch-and-clear the recorded failure reason for a request."""
        return self._last_api_errors.pop((method, chat_id, message_id), None)

    def _note_benign_rejection(
        self, method: str, reason_class: str, chat_id: Any, message_id: Any
    ) -> None:
        """#746: one WARNING when 5 benign rejections of one kind land in 60 s.

        Keyed on ``(method, reason_class)`` — not the message — so it catches
        one message hammered (a stuck loop), many wrong ids (a routing bug)
        and many chats at once. Latched: at most one WARNING per key per
        window. Memory is bounded (a few keys, each trimmed to the window).
        """
        key = (method, reason_class)
        now = self._clock()
        hits = self._benign_hits.setdefault(key, deque())
        hits.append((now, chat_id, message_id))
        while hits and now - hits[0][0] > _BENIGN_BURST_WINDOW_S:
            hits.popleft()
        if len(hits) < _BENIGN_BURST_THRESHOLD:
            return
        last = self._benign_burst_warned_at.get(key)
        if last is not None and now - last < _BENIGN_BURST_WINDOW_S:
            return
        self._benign_burst_warned_at[key] = now
        logger.warning(
            "telegram.benign_rejection.burst",
            method=method,
            reason_class=reason_class,
            count=len(hits),
            window_s=_BENIGN_BURST_WINDOW_S,
            distinct_messages=len({(c, m) for _, c, m in hits}),
            message_ids=sorted({m for _, _, m in hits})[:5],
            chat_ids=sorted({c for _, c, _ in hits if c is not None})[:5],
        )

    def _failure_log(
        self, method: str, *, transient: bool
    ) -> tuple[Callable[..., Any], dict[str, Any]]:
        """The log level and extra fields for a failed request: ERROR, unless
        it is ``transient`` (HTTP 5xx, network) and something makes up for it."""
        if transient and method == "getUpdates":
            return self._poll_failure_log()
        if (
            transient
            and method == "editMessageText"
            and current_message_kind() in ("progress", "starting_card")
        ):
            # #1832: the message's next edit replaces the lost one. Edits that
            # change approval buttons are kind "keyboard", so they stay ERROR.
            return logger.warning, {"transient": True}
        return logger.error, {}

    def _poll_failure_log(self) -> tuple[Callable[..., Any], dict[str, Any]]:
        """#1111: count a transient getUpdates failure; pick its log level.

        WARNING, except ONE ERROR (``persistent=True``) the first time the
        outage reaches ``_POLL_OUTAGE_ERROR_AFTER_S`` — the issue watcher and
        ``/monitor`` still see a real outage. Reset by ``_note_poll_success``.
        """
        now = self._clock()
        if self._poll_failing_since is None:
            self._poll_failing_since = now
        self._poll_failures += 1
        failing_for_s = round(now - self._poll_failing_since, 1)
        fields: dict[str, Any] = {
            "consecutive_failures": self._poll_failures,
            "failing_for_s": failing_for_s,
        }
        if (
            not self._poll_outage_escalated
            and failing_for_s >= _POLL_OUTAGE_ERROR_AFTER_S
        ):
            self._poll_outage_escalated = True
            return logger.error, {**fields, "persistent": True}
        return logger.warning, {**fields, "transient": True}

    def _note_poll_success(self) -> None:
        """#1111: one INFO when getUpdates works again after failing."""
        if self._poll_failing_since is None:
            return
        logger.info(
            "telegram.poll_recovered",
            consecutive_failures=self._poll_failures,
            outage_s=round(self._clock() - self._poll_failing_since, 1),
            escalated=self._poll_outage_escalated,
        )
        self._poll_failures = 0
        self._poll_failing_since = None
        self._poll_outage_escalated = False

    def _parse_telegram_envelope(
        self,
        *,
        method: str,
        resp: httpx.Response,
        payload: Any,
        request_payload: Any = None,
    ) -> Any | None:
        if not isinstance(payload, dict):
            logger.error(
                "telegram.invalid_payload",
                method=method,
                url=_safe_url(resp.request.url),
                payload=payload,
            )
            self._record_api_error(method, request_payload, "invalid payload")
            return None

        if not payload.get("ok"):
            if payload.get("error_code") == 429:
                retry_after = retry_after_from_payload(payload)
                retry_after = 5.0 if retry_after is None else retry_after
                logger.warning(
                    "telegram.rate_limited",
                    method=method,
                    url=_safe_url(resp.request.url),
                    retry_after=retry_after,
                )
                raise TelegramRetryAfter(retry_after)
            chat_id, message_id = _payload_target(request_payload)
            logger.error(
                "telegram.api_error",
                method=method,
                url=_safe_url(resp.request.url),
                payload=payload,
                chat_id=chat_id,
                message_id=message_id,
                kind=current_message_kind(),
            )
            self._record_api_error(
                method,
                request_payload,
                str(payload.get("description") or payload.get("error_code") or "?"),
            )
            return None

        logger.debug("telegram.response", method=method, payload=payload)
        return payload.get("result")

    async def _post_once(
        self,
        method: str,
        *,
        json: dict[str, Any] | None,
        data: dict[str, Any] | None,
        files: dict[str, Any] | None,
        **timeout_kwargs: Any,
    ) -> httpx.Response:
        if json is not None:
            return await self._http_client.post(
                f"{self._base}/{method}", json=json, **timeout_kwargs
            )
        return await self._http_client.post(
            f"{self._base}/{method}", data=data, files=files, **timeout_kwargs
        )

    @staticmethod
    def _should_retry(method: str, exc: httpx.HTTPError) -> bool:
        if method == "getUpdates":
            return False  # the poll loop retries on its own
        if isinstance(exc, _UNSENT_ERRORS):
            return True
        return method in _IDEMPOTENT_METHODS and isinstance(
            exc, _IDEMPOTENT_RETRY_ERRORS
        )

    async def _request(
        self,
        method: str,
        *,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        request_timeout: float | None = None,
        raise_transient: bool = False,
    ) -> Any | None:
        request_payload = json if json is not None else data
        logger.debug("telegram.request", method=method, payload=request_payload)
        if method == "sendMessage":
            # #1029: the flag describes the latest send to the chat only.
            self._unconfirmed_sends.discard(_payload_target(request_payload)[0])
            self._resendable_sends.discard(_payload_target(request_payload)[0])
        timeout_kwargs: dict[str, Any] = {}
        if request_timeout is not None:
            timeout_kwargs["timeout"] = request_timeout
        try:
            try:
                resp = await self._post_once(
                    method, json=json, data=data, files=files, **timeout_kwargs
                )
            except httpx.HTTPError as first:
                if not self._should_retry(method, first):
                    raise
                # httpx drops the failed connection, so this goes out on a
                # fresh one.
                retry_chat_id, _ = _payload_target(request_payload)
                logger.warning(
                    "telegram.network_retry",
                    method=method,
                    error_type=first.__class__.__name__,
                    chat_id=retry_chat_id,
                )
                resp = await self._post_once(
                    method, json=json, data=data, files=files, **timeout_kwargs
                )
        except httpx.HTTPError as exc:
            if raise_transient:
                raise _TransientRead(exc.__class__.__name__) from exc
            exc_url = getattr(exc.request, "url", None)
            chat_id, message_id = _payload_target(request_payload)
            # #1029: the request may have reached Telegram, and a send can't
            # be repeated or looked up — the message may exist with an id
            # Untether never learns. Remember it so the caller can tell this
            # from a send that certainly failed.
            delivery_unknown = method == "sendMessage" and isinstance(
                exc, _IDEMPOTENT_RETRY_ERRORS
            )
            if delivery_unknown and chat_id is not None:
                self._unconfirmed_sends.add(chat_id)
                while len(self._unconfirmed_sends) > 64:
                    self._unconfirmed_sends.pop()
            if isinstance(exc, _UNSENT_ERRORS):
                self._note_resendable_send(method, request_payload)
            log, log_fields = self._failure_log(
                method, transient=isinstance(exc, httpx.TransportError)
            )
            log(
                "telegram.network_error",
                method=method,
                url=_safe_url(exc_url) if exc_url is not None else None,
                error=str(exc),
                error_type=exc.__class__.__name__,
                chat_id=chat_id,
                message_id=message_id,
                kind=current_message_kind(),
                delivery_unknown=delivery_unknown,
                **log_fields,
            )
            self._record_api_error(
                method, request_payload, f"network error: {exc.__class__.__name__}"
            )
            return None

        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if resp.status_code == 429:
                retry_after: float | None = None
                try:
                    response_payload = resp.json()
                except Exception as parse_exc:  # noqa: BLE001
                    logger.debug(
                        "telegram.rate_limit.parse_failed",
                        method=method,
                        error=str(parse_exc),
                    )
                    response_payload = None
                if isinstance(response_payload, dict):
                    retry_after = retry_after_from_payload(response_payload)
                retry_after = 5.0 if retry_after is None else retry_after
                logger.warning(
                    "telegram.rate_limited",
                    method=method,
                    status=resp.status_code,
                    url=_safe_url(resp.request.url),
                    retry_after=retry_after,
                )
                raise TelegramRetryAfter(retry_after) from exc
            if raise_transient and resp.status_code >= 500:
                raise _TransientRead(f"http {resp.status_code}") from exc
            body = resp.text
            chat_id, message_id = _payload_target(request_payload)
            description = _error_description(resp)
            if resp.status_code >= 500:
                self._note_resendable_send(method, request_payload)
            benign = (
                classify_benign_rejection(method, description, message_id)
                if resp.status_code == 400
                else None
            )
            if benign is not None:
                # #746: an expected race (message gone / not modified / can't
                # be edited) — INFO, so restart orphan cleanup and no-op edits
                # no longer raise ERROR lines. No URL: keeps the token out.
                logger.info(
                    "telegram.benign_rejection",
                    method=method,
                    status=resp.status_code,
                    reason_class=benign,
                    description=description,
                    chat_id=chat_id,
                    message_id=message_id,
                    kind=current_message_kind(),
                )
                self._note_benign_rejection(method, benign, chat_id, message_id)
            else:
                log, log_fields = self._failure_log(
                    method, transient=resp.status_code >= 500
                )
                log(
                    "telegram.http_error",
                    method=method,
                    status=resp.status_code,
                    url=_safe_url(resp.request.url),
                    error=str(exc),
                    body=body,
                    # #823: which chat/message a failed request targeted
                    # (message_ids are per chat, so both are needed).
                    chat_id=chat_id,
                    message_id=message_id,
                    kind=current_message_kind(),
                    **log_fields,
                )
            # #746 D4: record the readable Telegram description when there is
            # one (matches the envelope path), else the raw body.
            self._record_api_error(
                method,
                request_payload,
                description or f"http {resp.status_code}: {body[:200]}",
            )
            return None

        try:
            response_payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            body = resp.text
            logger.error(
                "telegram.bad_response",
                method=method,
                status=resp.status_code,
                url=_safe_url(resp.request.url),
                error=str(exc),
                error_type=exc.__class__.__name__,
                body=body,
            )
            return None

        return self._parse_telegram_envelope(
            method=method,
            resp=resp,
            payload=response_payload,
            request_payload=request_payload,
        )

    def _decode_result(
        self,
        *,
        method: str,
        payload: Any,
        model: type[T],
    ) -> T | None:
        if payload is None:
            return None
        try:
            return msgspec.convert(payload, type=model)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "telegram.decode_error",
                method=method,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            return None

    async def _post(
        self,
        method: str,
        json_data: dict[str, Any],
        *,
        request_timeout: float | None = None,
    ) -> Any | None:
        return await self._request(
            method, json=json_data, request_timeout=request_timeout
        )

    async def _post_form(
        self,
        method: str,
        data: dict[str, Any],
        files: dict[str, Any],
    ) -> Any | None:
        return await self._request(
            method, data=data, files=files, request_timeout=self._bulk_timeout_s
        )

    async def get_updates(
        self,
        offset: int | None,
        timeout_s: int = 50,
        allowed_updates: list[str] | None = None,
    ) -> list[Update] | None:
        params: dict[str, Any] = {"timeout": timeout_s}
        if offset is not None:
            params["offset"] = offset
        if allowed_updates is not None:
            params["allowed_updates"] = allowed_updates
        result = await self._post("getUpdates", params, request_timeout=timeout_s + 20)
        if result is None or not isinstance(result, list):
            return None
        self._note_poll_success()
        try:
            return msgspec.convert(result, type=list[Update])
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "telegram.decode_error",
                method="getUpdates",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            return None

    async def _read_with_retries(
        self, method: str, call: Callable[[bool], Awaitable[T | None]]
    ) -> T | None:
        """``call(raise_transient)``: the last try fails and logs as before."""
        for delay in _READ_RETRY_DELAYS_S:
            try:
                return await call(True)
            except _TransientRead as exc:
                logger.warning(
                    "telegram.read_retry", method=method, error=str(exc), delay_s=delay
                )
                await anyio.sleep(delay)
        return await call(False)

    async def get_file(self, file_id: str) -> File | None:
        result = await self._read_with_retries(
            "getFile",
            lambda raise_transient: self._request(
                "getFile", json={"file_id": file_id}, raise_transient=raise_transient
            ),
        )
        return self._decode_result(method="getFile", payload=result, model=File)

    async def download_file(self, file_path: str) -> bytes | None:
        # #204: reject file_path values that could redirect the request away
        # from api.telegram.org.  Telegram's documented shape is a relative
        # path ("documents/file_123.txt") — any scheme marker or parent-dir
        # reference indicates a tampered/spoofed getFile response and we
        # should not construct the URL.
        if "://" in file_path or ".." in file_path or file_path.startswith("/"):
            logger.error(
                "telegram.file_path_rejected",
                file_path_prefix=file_path[:32],
                reason="scheme_or_traversal",
            )
            return None
        url = f"{self._file_base}/{file_path}"
        return await self._read_with_retries(
            "download_file",
            lambda raise_transient: self._download_once(url, raise_transient),
        )

    async def _download_once(self, url: str, raise_transient: bool) -> bytes | None:
        try:
            resp = await self._http_client.get(url, timeout=self._bulk_timeout_s)
        except httpx.HTTPError as exc:
            if raise_transient:
                raise _TransientRead(exc.__class__.__name__) from exc
            request_url = getattr(exc.request, "url", None)
            logger.error(
                "telegram.file_network_error",
                url=_safe_url(request_url) if request_url is not None else None,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            return None
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if resp.status_code == 429:
                retry_after: float | None = None
                try:
                    response_payload = resp.json()
                except Exception as parse_exc:  # noqa: BLE001
                    logger.debug(
                        "telegram.rate_limit.parse_failed",
                        method="download_file",
                        error=str(parse_exc),
                    )
                    response_payload = None
                if isinstance(response_payload, dict):
                    retry_after = retry_after_from_payload(response_payload)
                retry_after = 5.0 if retry_after is None else retry_after
                logger.warning(
                    "telegram.rate_limited",
                    method="download_file",
                    status=resp.status_code,
                    url=_safe_url(resp.request.url),
                    retry_after=retry_after,
                )
                raise TelegramRetryAfter(retry_after) from exc
            if raise_transient and resp.status_code >= 500:
                raise _TransientRead(f"http {resp.status_code}") from exc
            logger.error(
                "telegram.file_http_error",
                status=resp.status_code,
                url=_safe_url(resp.request.url),
                error=str(exc),
                body=resp.text,
            )
            return None
        return resp.content

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        disable_notification: bool | None = False,
        message_thread_id: int | None = None,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        replace_message_id: int | None = None,
        wait: bool = True,
        on_failure: Callable[[SendOutcome], None] | None = None,
    ) -> Message | None:
        """``on_failure`` (#1207) gets the outcome of a send that returns
        None, from inside the request — wherever the caller is by then."""
        params: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if disable_notification is not None:
            params["disable_notification"] = disable_notification
        if reply_to_message_id is not None:
            params["reply_to_message_id"] = reply_to_message_id
            # #1863: a deleted message is no reason to lose this one. Without the
            # reply only message_thread_id keeps it in its topic.
            params["allow_sending_without_reply"] = True
        if message_thread_id is not None:
            params["message_thread_id"] = message_thread_id
        if entities is not None:
            params["entities"] = entities
        if parse_mode is not None:
            params["parse_mode"] = parse_mode
        params["link_preview_options"] = {"is_disabled": True}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        result = await self._post("sendMessage", params)
        message = self._decode_result(
            method="sendMessage", payload=result, model=Message
        )
        if message is None and on_failure is not None:
            on_failure(self._send_outcome(chat_id))
        return message

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
        disable_notification: bool | None = False,
        caption: str | None = None,
    ) -> Message | None:
        params: dict[str, Any] = {"chat_id": chat_id}
        if disable_notification is not None:
            params["disable_notification"] = disable_notification
        if reply_to_message_id is not None:
            params["reply_to_message_id"] = reply_to_message_id
            params["allow_sending_without_reply"] = True  # #1863
        if message_thread_id is not None:
            params["message_thread_id"] = message_thread_id
        if caption is not None:
            params["caption"] = caption
        # #1056: every caller sends a file to keep (outbox delivery, /file
        # get, command attachments). Without this, the Bot API's server-side
        # content type detection turns a .webp into a sticker (and can turn
        # other media into a non-document message), losing the original file.
        params["disable_content_type_detection"] = True
        result = await self._post_form(
            "sendDocument",
            params,
            files={"document": (filename, content)},
        )
        return self._decode_result(method="sendDocument", payload=result, model=Message)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        wait: bool = True,
    ) -> Message | None:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if entities is not None:
            params["entities"] = entities
        if parse_mode is not None:
            params["parse_mode"] = parse_mode
        params["link_preview_options"] = {"is_disabled": True}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        result = await self._post("editMessageText", params)
        return self._decode_result(
            method="editMessageText",
            payload=result,
            model=Message,
        )

    async def delete_message(
        self,
        chat_id: int,
        message_id: int,
    ) -> bool:
        result = await self._post(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
        )
        logger.debug(
            "telegram.message.deleted",
            chat_id=chat_id,
            message_id=message_id,
            success=bool(result),
        )
        return bool(result)

    async def set_my_commands(
        self,
        commands: list[dict[str, Any]],
        *,
        scope: dict[str, Any] | None = None,
        language_code: str | None = None,
    ) -> bool:
        params: dict[str, Any] = {"commands": commands}
        if scope is not None:
            params["scope"] = scope
        if language_code is not None:
            params["language_code"] = language_code
        result = await self._post("setMyCommands", params)
        return bool(result)

    async def get_me(self) -> User | None:
        result = await self._post("getMe", {})
        return self._decode_result(method="getMe", payload=result, model=User)

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool | None = None,
    ) -> bool:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text is not None:
            params["text"] = text
        if show_alert is not None:
            params["show_alert"] = show_alert
        result = await self._post("answerCallbackQuery", params)
        return bool(result)

    async def get_chat(self, chat_id: int) -> Chat | None:
        result = await self._post("getChat", {"chat_id": chat_id})
        return self._decode_result(method="getChat", payload=result, model=Chat)

    async def get_chat_member(self, chat_id: int, user_id: int) -> ChatMember | None:
        result = await self._post(
            "getChatMember", {"chat_id": chat_id, "user_id": user_id}
        )
        return self._decode_result(
            method="getChatMember",
            payload=result,
            model=ChatMember,
        )

    async def create_forum_topic(self, chat_id: int, name: str) -> ForumTopic | None:
        result = await self._post(
            "createForumTopic", {"chat_id": chat_id, "name": name}
        )
        return self._decode_result(
            method="createForumTopic",
            payload=result,
            model=ForumTopic,
        )

    async def edit_forum_topic(
        self,
        chat_id: int,
        message_thread_id: int,
        name: str,
    ) -> bool:
        result = await self._post(
            "editForumTopic",
            {
                "chat_id": chat_id,
                "message_thread_id": message_thread_id,
                "name": name,
            },
        )
        if result:
            return True
        error = self.pop_last_api_error("editForumTopic", chat_id, None)
        return TOPIC_NOT_MODIFIED in (error or "")
