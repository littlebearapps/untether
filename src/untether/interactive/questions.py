"""AskUserQuestion flow state and helpers (#960).

Moved verbatim out of ``runners/claude.py``. A question is a control request
(it is registered in :mod:`.registry` like any approval) plus the state here:
the pending-question entry a typed reply routes to (scoped by chat, #144),
the multi-question flow its option buttons step through, and a short memo of
flows already answered or withdrawn (#698, #684). Engine-neutral: options may
be Claude's ``{"label": ...}`` dicts or an engine's plain strings
(:func:`option_label`).
"""

from __future__ import annotations

import html
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from ..markdown import literal_markdown, utf16_len, visible_controls
from .registry import (
    _REQUEST_TO_INPUT,
    _REQUEST_TO_SESSION,
    _REQUEST_TO_THREAD,
    Decision,
    answer_control_request,
    request_stopping,
)

# A1: Pending AskUserQuestion requests: request_id -> (channel_id, question text)
# When Claude Code asks a question, the user can reply via Telegram text.
# Scoped by channel_id to prevent cross-chat message stealing (#144).
_PENDING_ASK_REQUESTS: dict[str, tuple[int, str]] = {}


@dataclass(slots=True)
class AskQuestionState:
    """Tracks multi-question AskUserQuestion flow state."""

    request_id: str
    channel_id: int
    questions: list[dict[str, Any]]
    current_index: int = 0
    answers: dict[str, str] = field(default_factory=dict)
    awaiting_text: bool = False  # True when "Other" was clicked
    # Who clicked it (user ids); empty when Telegram didn't say.
    awaiting_from: set[int] = field(default_factory=set)
    # When the current question was asked, not when it was on the screen: only
    # Telegram's answer says that (``tap_guard.first_shown``).
    asked_at: float = field(default_factory=time.monotonic)
    # #1850: the engine isn't blocked on it: any message steered into its turn
    # can be the answer (Codex's async question tool). The id the answer from
    # the card is steered with, so it can be reported if it's never read (#1876).
    steer_uuid: str | None = None


# Active AskUserQuestion flows: request_id -> AskQuestionState
_ASK_QUESTION_FLOWS: dict[str, AskQuestionState] = {}

# #698: flows that were answered and torn down: request_id -> (channel_id, ts).
# #550 strips the inline keyboard so late taps can't fire
# ``ask_question.flow_missing``, but that strip is an async outbox edit issued
# *after* the flow is popped — and a tap already in flight cannot be recalled,
# so the losing side of that race is unavoidable (1s on nsd; wider in a busy
# group chat where the edit queues behind other traffic). Remembering the
# answered flow briefly lets a late tap resolve to "already answered" instead
# of looking like an unexplained missing flow.
# #684: values are (channel_id, ts, outcome) — ``outcome`` is ``answered``
# or ``cancelled`` (the CLI withdrew the question), so a late tap can say
# "No longer needed" rather than "Already answered".
_ANSWERED_ASK_FLOWS: dict[str, tuple[int, float, str]] = {}
ANSWERED_ASK_FLOW_TTL_S: float = 300.0
_ANSWERED_ASK_FLOWS_MAX = 32


def pending_control_requests_for_session(session_id: str | None) -> int:
    """Return how many control requests for ``session_id`` are still awaiting
    a response (approval buttons or AskUserQuestion).

    This is the **authoritative** "is this session blocked on the user?"
    signal: :data:`_REQUEST_TO_SESSION` is populated the moment a
    ``control_request`` is intercepted and popped again in
    :func:`write_control_response` (and in the Telegram callback handlers)
    as soon as the request is answered — so an entry means the request is
    genuinely outstanding right now, not merely that one happened earlier.

    #495/#499/#500: the stall detector previously inferred this from
    presentation state (``_has_pending_approval`` — the most recent action's
    ``inline_keyboard`` detail) or from the JSONL ring buffer
    (``_approval_pending`` — then the newest ring entry). Both are
    "most recent thing" heuristics and both go stale during a long approval
    wait: an ExitPlanMode permission request carries no ``inline_keyboard``
    detail, and after hours of waiting the newest ring entry is a stale
    ``user``/``result`` frame. The registry does not go stale. #697: the
    watchdog now consults this registry first, keeping a non-positional
    backward scan of the ring buffer only as a True-only fallback.

    The post-result idle watchdog and the pre-result silence cap already
    consult these same registries to decide whether to defer; this helper
    centralises that query so the three consumers cannot drift apart.
    """
    if not session_id:
        return 0
    pending = sum(1 for v in _REQUEST_TO_SESSION.values() if v == session_id)
    pending += sum(
        1 for k in _PENDING_ASK_REQUESTS if _REQUEST_TO_SESSION.get(k) == session_id
    )
    return pending


def _in_thread(
    request_id: str, thread_filter: Callable[[int | None], bool] | None
) -> bool:
    # #1274: the topic the request was raised in (bound at registration).
    return thread_filter is None or thread_filter(_REQUEST_TO_THREAD.get(request_id))


def get_pending_ask_request(
    channel_id: int | None = None,
    thread_filter: Callable[[int | None], bool] | None = None,
    request_filter: Callable[[str], bool] | None = None,
) -> tuple[str, str] | None:
    """Return the oldest pending AskUserQuestion for *channel_id*, or None.

    When *channel_id* is provided, only requests from that channel are
    returned — preventing cross-chat message stealing (#144).
    ``thread_filter`` (``telegram.topics.thread_filter_for``) also limits it
    to the message's forum topic (#1274); ``request_filter`` to the requests
    a reply can be about (#1827).
    """
    for request_id, (ch, question) in _PENDING_ASK_REQUESTS.items():
        if channel_id is not None and ch != channel_id:
            continue
        if not _in_thread(request_id, thread_filter):
            continue
        if request_filter is not None and not request_filter(request_id):
            continue
        return request_id, question
    return None


async def answer_ask_question(request_id: str, answer: str) -> bool:
    """Answer a pending AskUserQuestion by denying with the user's response.

    The deny message contains the user's answer so Claude Code reads it and
    continues with that information. ``Decision.answer`` carries the raw
    answer for an engine that words its own reply.
    """
    _PENDING_ASK_REQUESTS.pop(request_id, None)
    deny_message = (
        f"The user answered your question via Telegram:\n\n"
        f'"{answer}"\n\n'
        f"Use this answer and continue. Do not call AskUserQuestion again "
        f"for this same question."
    )
    return await answer_control_request(
        request_id,
        Decision(
            approved=False,
            action="answer",
            deny_message=deny_message,
            answer=answer,
        ),
    )


async def answer_ask_question_with_options(request_id: str) -> bool:
    """Send a structured answer for an AskUserQuestion flow with collected answers.

    Approves the request with updatedInput containing the answers dict.
    """
    flow = _ASK_QUESTION_FLOWS.pop(request_id, None)
    _PENDING_ASK_REQUESTS.pop(request_id, None)
    if flow is None:
        return False
    _record_answered_ask_flow(request_id, flow.channel_id)

    # Update the stored input to include answers
    stored_input = _REQUEST_TO_INPUT.get(request_id)
    if stored_input is not None:
        stored_input["answers"] = flow.answers

    return await answer_control_request(
        request_id, Decision(approved=True, action="answer", answers=flow.answers)
    )


def _record_answered_ask_flow(
    request_id: str, channel_id: int, *, outcome: str = "answered"
) -> None:
    """Remember that *request_id*'s AskUserQuestion flow was answered (#698)
    — or withdrawn by the CLI (``outcome="cancelled"``, #684)."""
    now = time.monotonic()
    for rid, (_ch, ts, _outcome) in list(_ANSWERED_ASK_FLOWS.items()):
        if now - ts > ANSWERED_ASK_FLOW_TTL_S:
            del _ANSWERED_ASK_FLOWS[rid]
    # Re-recording moves the entry to the end, so insertion order stays
    # oldest → newest (the size cap below evicts from the front).
    _ANSWERED_ASK_FLOWS.pop(request_id, None)
    _ANSWERED_ASK_FLOWS[request_id] = (channel_id, now, outcome)
    while len(_ANSWERED_ASK_FLOWS) > _ANSWERED_ASK_FLOWS_MAX:
        _ANSWERED_ASK_FLOWS.pop(next(iter(_ANSWERED_ASK_FLOWS)))


def recently_answered_ask_flow(channel_id: int | None = None) -> str | None:
    """Return the request_id of a just-answered AskUserQuestion flow, or None.

    #698: lets the callback handler tell a late tap on an already-answered
    keyboard ("Already answered", INFO) apart from a genuinely unexplained
    missing flow (WARNING). Scoped by channel so one chat's late tap cannot
    claim another chat's answer.
    """
    resolved = recently_resolved_ask_flow(channel_id)
    return resolved[0] if resolved is not None else None


def recently_resolved_ask_flow(
    channel_id: int | None = None,
) -> tuple[str, str] | None:
    """Like :func:`recently_answered_ask_flow`, with the outcome (#684).

    Returns ``(request_id, outcome)`` — ``answered`` or ``cancelled`` (the
    CLI withdrew the question) — or None. The **newest** resolution in the
    chat wins (#1071: it used to return the oldest one still in the TTL, so
    a late tap was logged against, and toasted for, an earlier question).
    """
    now = time.monotonic()
    newest: tuple[float, str, str] | None = None
    for rid, (ch, ts, outcome) in list(_ANSWERED_ASK_FLOWS.items()):
        if now - ts > ANSWERED_ASK_FLOW_TTL_S:
            del _ANSWERED_ASK_FLOWS[rid]
            continue
        if channel_id is not None and ch != channel_id:
            continue
        if newest is None or ts >= newest[0]:
            newest = (ts, rid, outcome)
    return None if newest is None else (newest[1], newest[2])


def get_ask_question_flow(
    channel_id: int | None = None,
    thread_filter: Callable[[int | None], bool] | None = None,
    request_filter: Callable[[str], bool] | None = None,
) -> AskQuestionState | None:
    """Return the active AskUserQuestion flow for *channel_id*, or None
    (scoped as in :func:`get_pending_ask_request`)."""
    for flow in _ASK_QUESTION_FLOWS.values():
        if channel_id is not None and flow.channel_id != channel_id:
            continue
        if not _in_thread(flow.request_id, thread_filter):
            continue
        if request_filter is not None and not request_filter(flow.request_id):
            continue
        return flow
    return None


def open_ask_requests(
    channel_id: int,
    thread_filter: Callable[[int | None], bool] | None = None,
    request_filter: Callable[[str], bool] | None = None,
) -> list[str]:
    """Requests with a question open here, oldest first (scoped as in
    :func:`get_pending_ask_request`); not those of a run being cancelled."""
    asked = {rid: channel for rid, (channel, _) in _PENDING_ASK_REQUESTS.items()}
    for flow in _ASK_QUESTION_FLOWS.values():
        asked.setdefault(flow.request_id, flow.channel_id)
    return [
        rid
        for rid, channel in asked.items()
        if channel == channel_id
        and not request_stopping(rid)
        and _in_thread(rid, thread_filter)
        and (request_filter is None or request_filter(rid))
    ]


def open_question_text(request_id: str) -> str:
    """The question *request_id* is on now."""
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    if flow is not None and flow.current_index < len(flow.questions):
        return str(flow.questions[flow.current_index].get("question", ""))
    return _PENDING_ASK_REQUESTS.get(request_id, (0, ""))[1]


_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
# The "· 3m 47s" a waiting row gets after its first line, as a key.
_ELAPSED_KEY_RE = re.compile(r"(?:\d+m)?\d+s")
_ELAPSED_TAIL_RE = re.compile(r"(?:\d+m)?\d+s$")


def _line_keys(text: str) -> list[tuple[str, bool]]:
    """Each line's letters and digits (and ❓), and whether a card cut it."""
    keys = []
    for line in _BR_TAG_RE.sub("\n", text).splitlines():
        key = "".join(ch for ch in line.lower() if ch.isalnum() or ch == "❓")
        if key:
            keys.append((key, line.rstrip().endswith("…")))
    return keys


def _shows_question(question: str, text: str, *, whole: bool = False) -> bool:
    """*text* has the whole of *question*, or its start up to a stated cut
    (not with ``whole``)."""
    wanted = [key for key, _ in _line_keys(question)]
    lines = _line_keys(text)
    for start, (first, _) in enumerate(lines):
        if first.startswith(wanted[0]) and _ELAPSED_KEY_RE.match(
            first[len(wanted[0]) :]
        ):
            first = wanted[0]
        shown = [(first, lines[start][1]), *lines[start + 1 :]]
        for want, (have, cut) in zip(wanted, shown, strict=False):
            if not whole and cut and len(have) > 1 and want.startswith(have):
                return True
            if have != want:
                break
        else:
            if len(shown) >= len(wanted):
                return True
    return False


def questions_in_text(request_id: str, text: str) -> set[int]:
    """Which of *request_id*'s questions a card's text shows, by index."""
    asked, _current = _asked_texts(request_id)
    return {n for n, question in enumerate(asked) if _shows_question(question, text)}


def questions_behind(approval_id: str, text: str) -> list[tuple[str, int]]:
    """The open questions, as (request id, index), of *approval_id*'s run that
    the *text* of its card shows whole while the approval has the buttons."""
    session = _REQUEST_TO_SESSION.get(approval_id)
    found = []
    for request_id in {*_ASK_QUESTION_FLOWS, *_PENDING_ASK_REQUESTS}:
        if session is None or _REQUEST_TO_SESSION.get(request_id) != session:
            continue
        asked, current = _asked_texts(request_id)
        if current < len(asked) and _shows_question(asked[current], text, whole=True):
            found.append((request_id, current))
    return found


def _asked_texts(request_id: str) -> tuple[list[str], int]:
    """*request_id*'s questions as a card words them, and the current index."""
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    if flow is None:
        flow = AskQuestionState(
            request_id, 0, [{"question": open_question_text(request_id)}]
        )
    asked = [
        "".join(_question_parts(replace(flow, current_index=index))[:2])
        for index in range(len(flow.questions))
    ]
    return asked, flow.current_index


def quote_is_of_another_question(request_id: str, quote: str, body: str) -> bool:
    """#1817: the words picked out of the message replied to aren't about
    *request_id*'s current question: they are another question's, or no longer
    in *body*, as the card has moved on since."""

    def keys(text: str) -> list[str]:
        return [_ELAPSED_TAIL_RE.sub("", key) for key, _ in _line_keys(text)]

    def within(text: str) -> bool:
        whole = "".join(keys(text))
        return all(line in whole for line in keys(quote))

    asked, current = _asked_texts(request_id)
    if within(asked[current]):
        return False
    return any(map(within, asked)) or not within(body)


def reply_is_to_another_question(
    request_id: str,
    text: str | None,
    about: tuple[str, int | None] | None,
    *,
    notice: bool = False,
) -> bool:
    """#1817: the message replied to asks something other than *request_id*'s
    current question. ``about``, recorded when the message was sent, settles
    which request it is: two can ask the same thing. *text*, what the reply
    carries of it, settles which question of it: a card moves on. A ``notice``
    (a push) stays as it was sent, and needn't show the question."""
    if about is not None and about[0] != request_id:
        return True
    if text and "❓" not in text and not notice:
        return False  # an answer, a notice: no question on it
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    current = flow.current_index if flow is not None else 0
    if text and not notice and (asked := questions_in_text(request_id, text)):
        return current not in asked
    return about is not None and about[1] not in (None, current)


def awaits_text_from(flow: AskQuestionState, sender_id: int | None) -> bool:
    """*sender_id* tapped **Other** on *flow*'s question (or it isn't known
    who did)."""
    return flow.awaiting_text and (
        not flow.awaiting_from or sender_id in flow.awaiting_from
    )


def typed_answer_target(
    channel_id: int,
    thread_filter: Callable[[int | None], bool] | None = None,
    request_filter: Callable[[str], bool] | None = None,
    *,
    sender_id: int | None = None,
) -> str | None:
    """The request *sender_id*'s typed message answers: the one whose **Other**
    they tapped, else the oldest, one that waits for someone else's text last."""
    waiting = open_ask_requests(channel_id, thread_filter, request_filter)

    def rank(request_id: str) -> int:
        flow = _ASK_QUESTION_FLOWS.get(request_id)
        if flow is None or not flow.awaiting_text:
            return 1
        return 0 if awaits_text_from(flow, sender_id) else 2

    return min(waiting, key=rank, default=None)


def await_typed_answer(flow: AskQuestionState, sender_id: int | None) -> None:
    """*sender_id* tapped **Other**: their next typed message is for this
    question, not for one whose Other they tapped earlier and left."""
    thread = _REQUEST_TO_THREAD.get(flow.request_id)
    for other in _ASK_QUESTION_FLOWS.values():
        if (
            other is not flow
            and other.channel_id == flow.channel_id
            and _REQUEST_TO_THREAD.get(other.request_id) == thread
            and awaits_text_from(other, sender_id)
        ):
            other.awaiting_from.discard(sender_id)  # type: ignore[arg-type]
            other.awaiting_text = bool(other.awaiting_from)
    flow.awaiting_text = True
    if sender_id is not None:
        flow.awaiting_from.add(sender_id)


# #1818: (when, channel, thread, request id) of the latest answers, each
# question of a series too, so text typed right after one isn't taken for
# another question. A message refused because its question is new counts as well
# (#1865). "When" is when it arrived, not when it was handled.
_ANSWERS: deque[tuple[float, int, int | None, str]] = deque(maxlen=32)


def note_answer(request_id: str, at: float | None = None) -> None:
    """*request_id*'s current question is being answered. ``at``: when the
    answer arrived. Nothing for a request that asks no question."""
    if request_stopping(request_id):
        return
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    pending = _PENDING_ASK_REQUESTS.get(request_id)
    channel = flow.channel_id if flow is not None else pending and pending[0]
    if channel is not None:
        thread = _REQUEST_TO_THREAD.get(request_id)
        at = time.monotonic() if at is None else at
        _ANSWERS.append((at, channel, thread, request_id))


def just_answered(
    arrived: float,
    within_s: float,
    channel_id: int,
    thread_filter: Callable[[int | None], bool] | None = None,
    request_filter: Callable[[str], bool] | None = None,
) -> bool:
    """A message that *arrived* so soon after an answer in this chat or topic
    is most likely the rest of it, not the answer to a question still open.
    ``request_filter``: only the answers to these requests count."""
    return any(
        channel == channel_id
        and (thread_filter is None or thread_filter(thread))
        and (request_filter is None or request_filter(request))
        and arrived - at < within_s
        for at, channel, thread, request in _ANSWERS
    )


class AskTap(NamedTuple):
    action: str
    option: str | None
    question: int | None
    request_id: str | None


_QUESTION_TAG_RE = re.compile(r"q(\d{1,3}):(?=.)")


def parse_ask_callback(args_text: str) -> AskTap:
    """Split ``aq:`` callback args: ``opt:N:qM:ID`` / ``other:qM:ID``, where M
    is the question's index (#1817). A keyboard drawn before an upgrade has no
    question (``opt:N:ID``), or no request id either (``opt:N``, #1274).
    """
    action, _, rest = (args_text or "").partition(":")
    action = action.lower()
    option: str | None = None
    if action == "opt":
        option, _, rest = rest.partition(":")
    question: int | None = None
    if tag := _QUESTION_TAG_RE.match(rest):
        question, rest = int(tag[1]), rest[tag.end() :]
    return AskTap(action, option or None, question, rest or None)


def ask_tap_is_current(tap: AskTap, flow: AskQuestionState) -> bool:
    """#1817: the tap answers the question *flow* is on. Without a number that
    is only certain when there is one question."""
    if tap.question is None:
        return len(flow.questions) == 1
    return tap.question == flow.current_index


def record_ask_answer(
    flow: AskQuestionState, answer: str, *, at: float | None = None
) -> bool:
    """Answer *flow*'s current question and step on. True while more are left:
    the caller shows the next one. ``at``: when the answer arrived."""
    note_answer(flow.request_id, at)
    question = flow.questions[flow.current_index]
    key = question.get("question", f"Question {flow.current_index + 1}")
    flow.answers[key] = answer
    flow.current_index += 1
    flow.awaiting_text = False
    flow.awaiting_from.clear()
    flow.asked_at = time.monotonic()
    return flow.current_index < len(flow.questions)


# How long a question that was never confirmed on the screen (a lost edit) can
# hold typed text.
_NEVER_SHOWN_S = 60.0
# When a question without a flow (Claude's, without options) was asked.
_ASKED_AT: dict[str, float] = {}


def note_question_asked(request_id: str) -> None:
    _ASKED_AT[request_id] = time.monotonic()
    while len(_ASKED_AT) > _ANSWERED_ASK_FLOWS_MAX:
        del _ASKED_AT[next(iter(_ASKED_AT))]


def arrived_unread(
    request_id: str, arrived: float, within_s: float, first_shown: float | None
) -> bool:
    """#1818: a message that *arrived* before anybody can have read the current
    question of *request_id*: before it was on the screen, or within *within_s*
    of that. ``first_shown``: when Telegram took it."""
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    if first_shown is not None:
        return arrived - first_shown < within_s
    asked_at = flow.asked_at if flow is not None else _ASKED_AT.get(request_id)
    return asked_at is not None and arrived - asked_at < _NEVER_SHOWN_S


def ask_flow_for_callback(
    args_text: str, channel_id: int | None
) -> AskQuestionState | None:
    """The flow an ``aq:`` tap answers: the one its callback data names
    (#1274; it must belong to the tapping chat, #715), else the chat's flow."""
    request_id = parse_ask_callback(args_text).request_id
    if request_id is None:
        return get_ask_question_flow(channel_id=channel_id)
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    if flow is None or (channel_id is not None and flow.channel_id != channel_id):
        return None
    return flow


def get_ask_question_flow_by_id(request_id: str) -> AskQuestionState | None:
    """Return a specific AskUserQuestion flow, or None."""
    return _ASK_QUESTION_FLOWS.get(request_id)


# #1922: (request id, question index) -> the tap that answers it, from before
# Telegram's reply to that tap until the tap is over.
_TAP_CLAIMS: dict[tuple[str, int], str] = {}


def tap_holding(flow: AskQuestionState) -> str | None:
    """The tap that is answering *flow*'s current question: the first one counts,
    and no typed answer comes before it."""
    return _TAP_CLAIMS.get((flow.request_id, flow.current_index))


def claim_question(flow: AskQuestionState, owner: str) -> bool:
    question = (flow.request_id, flow.current_index)
    return _TAP_CLAIMS.setdefault(question, owner) == owner


def release_question(owner: str) -> None:
    for question in [q for q, tap in _TAP_CLAIMS.items() if tap == owner]:
        del _TAP_CLAIMS[question]


def note_answer_tap(
    command_id: str, args_text: str, channel_id: int, at: float
) -> None:
    """#1818: a tap that answers an open question, noted as it comes in: a
    message right behind it can be handled before the tap has been."""
    if command_id == "aq":
        tap, flow = (
            parse_ask_callback(args_text),
            ask_flow_for_callback(args_text, channel_id),
        )
        if flow is not None and tap.action == "opt" and ask_tap_is_current(tap, flow):
            note_answer(flow.request_id, at)
    elif command_id in ("claude_control", "ia"):
        # Approve or Deny on a question without options.
        note_answer(args_text.partition(":")[2], at)


def ask_flow_is_secret(request_id: str) -> bool:
    """#965 D5: the request's flow has a question an engine marked secret
    (Codex ``isSecret``): its typed answer is never echoed in the chat."""
    flow = _ASK_QUESTION_FLOWS.get(request_id)
    return flow is not None and any(q.get("secret") for q in flow.questions)


def option_label(opt: Any, index: int) -> str:
    """The button label of a question option (#960).

    Claude sends ``{"label": ..., "description": ...}`` dicts; Antigravity's
    ``ask_question`` sends plain strings. A dict without a label reads
    ``Option N`` as before.
    """
    if isinstance(opt, str):
        return opt
    return opt.get("label", f"Option {index + 1}")


def _question_card_units(text: str) -> int:
    # Conservative for both the Markdown and HTML paths, astral symbols too.
    return max(
        utf16_len(html.escape(text, quote=False)), utf16_len(literal_markdown(text))
    )


def _clip_question_card(text: str, budget: int) -> str:
    if _question_card_units(text) <= budget:
        return text
    if budget <= 0:
        return ""
    available = budget - _question_card_units("…")
    result: list[str] = []
    for char in text:
        size = _question_card_units(char)
        if size > available:
            break
        result.append(char)
        available -= size
    return "".join(result) + "…"


# #1816: a question fits a card beside its header and footer.
_QUESTION_CARD_UNITS = 3300
_CUT_NOTE_UNITS = 110


def _question_parts(flow: AskQuestionState) -> tuple[str, str, bool]:
    """(prefix, text, whether the question itself had to be cut)."""
    q = flow.questions[flow.current_index]
    text = visible_controls(str(q.get("question", "")))
    total = len(flow.questions)
    prefix = (
        f"❓ Question {flow.current_index + 1} of {total}: " if total > 1 else "❓ "
    )
    more = q.get("more") or []
    count = q.get("more_count", len(more))
    head, suffix = (f"\n+{count} more: ", " (type your answer)") if more else ("", "")
    room = _QUESTION_CARD_UNITS - _question_card_units(f"{prefix}{head}{suffix}…")
    cut = _question_card_units(text) > room
    if cut:
        shown = _clip_question_card(text, room - _CUT_NOTE_UNITS)
        text = (
            f"{shown}\n⚠️ Too long to show in full: {len(text) - len(shown) + 1} "
            "characters are missing. Type your answer instead."
        )
    if more:
        names = ", ".join(more) + (", …" if count > len(more) else "")
        left = _QUESTION_CARD_UNITS - _question_card_units(
            f"{prefix}{text}{head}{suffix}"
        )
        text += head + _clip_question_card(names, left) + suffix
    return prefix, text, cut


def format_question_message(
    flow: AskQuestionState, *, escape_html: bool = False
) -> str:
    """Format the current question in a flow as a display string.

    The question text is agent-authored free text and routinely contains
    angle brackets — a question about an inline ``<svg>``, a generic like
    ``list<T>``, a shell redirect. It is consumed under two different and
    incompatible rendering contracts:

    * ``escape_html=True`` — the caller builds a ``RenderedMessage`` carrying
      ``parse_mode="HTML"``. Telegram parses the whole body as HTML and
      accepts only a small tag whitelist, so an unescaped ``<svg>`` fails the
      **entire** request with ``400 Bad Request: can't parse entities:
      Unsupported start tag``. Because the ask-flow messages carry the option
      keyboard, losing that edit leaves the run unanswerable from Telegram
      (#713 — same class as the #199 fix in ``commands/auth.py``).
    * the default, ``escape_html=False`` — the caller stores the string as a
      progress action title (``advance_ask_action_model``, #709), which is
      rendered via ``render_markdown``. It stays as written, so that whatever
      masks a title (``/export``, a finished row, a notice) reads the real
      text; ``detail["literal_title"]`` has the card escape it when it is
      drawn (``markdown.literal_markdown``, #1816).

    Only the agent's text is escaped; the bot-authored ``❓ Question N of M:``
    prefix contains no HTML-special characters. ``quote=False`` because
    quotation marks are legal in HTML text content — escaping them would
    surface a literal ``&quot;`` for a merely quoted question.
    """
    prefix, question_text, _cut = _question_parts(flow)
    if escape_html:
        question_text = html.escape(question_text, quote=False)
    return prefix + question_text


def get_question_option_buttons(flow: AskQuestionState) -> list[list[dict[str, str]]]:
    """Build inline keyboard buttons for the current question's options."""
    q = flow.questions[flow.current_index]
    # #1816: no picking an answer to a question that isn't shown whole.
    options = [] if _question_parts(flow)[2] else q.get("options", [])
    # #1817: the question's number, so a tap can't answer the next one.
    target = f"q{flow.current_index}:{flow.request_id}"
    buttons: list[list[dict[str, str]]] = []
    for i, opt in enumerate(options[:4]):
        label = option_label(opt, i)
        # #1274: the request id makes a tap name its own question; it fits
        # the 64-byte limit whenever ``claude_control:approve:ID`` does.
        buttons.append([{"text": label, "callback_data": f"aq:opt:{i}:{target}"}])
    buttons.append(
        [
            {
                "text": "Other (type reply)",
                "callback_data": f"aq:other:{target}",
            }
        ]
    )
    return buttons
