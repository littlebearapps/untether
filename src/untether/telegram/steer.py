"""Steer follow-ups into a running Claude session (#775) or agy turn (#981).

Antigravity steers through Untether's agy gate (``PreInvocation
.injectSteps``, ``antigravity/gate_server.py``) when the plugin is
installed: the message is queued and injected before agy's next model call.

The loop calls :func:`maybe_steer` once per prompt, right before the prompt
would be queued behind a session (``dispatch_prompt_run``, i.e. after the
forward coalescer has produced the final prompt text). When the resolved
follow-up mode is ``steer`` and the chat's session is a live Claude process
still accepting steers, the text is written into it immediately and the user
gets a ``↪️ Steered into the current run`` reply; otherwise the caller carries
on down the unchanged queue path.

Only plain text and voice transcripts steer — files, media groups, forwards
and commands always queue (the caller passes ``steerable=False``). A pending
AskUserQuestion wins: plain text answers it before this is reached, and a
voice note is not steered past it either.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..arrival_mode import stricter_than_turn
from ..live_sessions import session_owned_elsewhere, steer_backend
from ..logging import get_logger
from ..model import ResumeToken
from ..transport import MessageRef, RenderedMessage, SendOptions
from .approval_originator import MODE_CHANGED_TEXT, answer_refusal, mode_refusal
from .followup_mode import FollowupMode, normalize_followup_mode, resolve_followup_mode

if TYPE_CHECKING:
    from .bridge import TelegramBridgeConfig
    from .chat_prefs import ChatPrefsStore
    from .topic_state import TopicStateStore
    from .topics import ThreadFilter

logger = get_logger(__name__)

FOLLOWUP_COMMAND_IDS: frozenset[str] = frozenset({"steer", "queue"})

STEERED_ACK = "\N{RIGHTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16} Steered into the current run."
# #1723: agy has ended its turn and only waits for background work.
STEER_HELD_ACK = (
    "\N{RIGHTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16} Sent to the current "
    "run. Antigravity is waiting for its background work and reads this when "
    "that finishes."
)
_WRITTEN = ("steered", "steered_held", "written_idle")

FallbackReason = Literal[
    "engine",
    "no_live",
    "closing",
    "starting",
    "queued",
    "other_chat",
    "options_changed",
    "plan_pending",
    "plan_approved",
]

# Default-mode fallback notices are sent once per (chat, thread, reason, run)
# so a chat set to steer isn't nagged on every message (#775).
_NOTICE_CAP = 256
_NOTICED: OrderedDict[tuple[Any, ...], None] = OrderedDict()


def split_followup_command(
    command_id: str | None, args_text: str | None
) -> tuple[FollowupMode, str] | None:
    """``/steer <text>`` / ``/queue <text>`` → (mode, text); None otherwise
    (other commands, or the bare form that sets the default)."""
    if command_id not in FOLLOWUP_COMMAND_IDS:
        return None
    text = (args_text or "").strip()
    mode = normalize_followup_mode(command_id)
    if not text or mode is None:
        return None
    return mode, text


def notice_is_html(engine: str) -> bool:
    """#1077: Antigravity's notices name a host command as <code>."""
    return engine == "antigravity"


def fallback_notice(reason: FallbackReason, engine: str) -> str:
    """The notice text. Antigravity's are Telegram HTML (``notice_is_html``);
    every other engine's stay plain text, byte-identical (Claude golden)."""
    arrow = "\N{RIGHTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16}"
    if reason == "engine":
        if engine == "antigravity":
            # #981: steer needs Untether's agy plugin on the host.
            return (
                f"{arrow} Steer needs Untether's agy plugin on this host "
                "(<code>untether agy-gate install</code>) — queued instead."
            )
        if engine == "codex":
            # #1524: Codex steers, but only on app-server (#964, #1444).
            return (
                f"{arrow} Codex steers on the app-server transport "
                '(transport = "app-server" under [engines.codex]) — queued instead.'
            )
        return f"{arrow} Steer isn't supported on {engine} — queued instead."
    if reason == "closing":
        return f"{arrow} The current run is ending — queued instead."
    if reason == "other_chat":
        return f"{arrow} That session belongs to another chat or topic, so it isn't steered — queued instead."
    if reason == "queued":
        # #1164: an earlier follow-up is still waiting to run.
        return (
            f"{arrow} Earlier messages are still waiting to run — queued behind them."
        )
    if reason == "options_changed":
        # #1824: also for /steer; the running turn keeps its old settings.
        return (
            f"{arrow} Settings changed since this run started, so this is queued "
            "and starts with the new ones."
        )
    if reason == "plan_pending":
        # #1822: also for /steer; never folded in behind the plan card.
        return (
            f"{arrow} A plan is waiting for your answer on its card, so this is "
            "queued. It runs once you've answered and that turn has ended."
        )
    if reason == "plan_approved":
        # #1822: it arrived before the Approve, so the plan didn't cover it.
        return (
            f"{arrow} You sent this before the plan was approved, so it isn't part "
            "of it — queued; it runs when this turn ends."
        )
    if reason == "starting":
        # #1077: agy binds its gate to the conversation only once the run
        # reports its session, so nothing can be steered in before that.
        return (
            f"{arrow} The Antigravity turn is still starting, so it can't take "
            "a message yet — queued; it runs when this turn ends."
        )
    if engine == "antigravity":
        return f"{arrow} No running Antigravity turn to steer — queued instead."
    if engine == "codex":
        return f"{arrow} No running Codex turn to steer — queued instead."
    return f"{arrow} No live Claude run to steer — queued instead."


def _active_run_ref(
    running_tasks: Mapping[MessageRef, Any],
    chat_id: int,
    thread_filter: ThreadFilter | None,
    *,
    engine: str,
    token: ResumeToken | None,
    project: str | None = None,
) -> MessageRef | None:
    """The progress ref of the working run in this chat/topic that a message
    for ``token``'s session queues behind, if any (a live session idling
    between turns doesn't count).

    #990: scoped like ``/new`` and ``/cancel`` (#826) — ``thread_filter``
    (from :func:`~.topics.thread_filter_for`) is matched against the *task's*
    thread, never the echoed ``ref.thread_id``, so a forum's General topic
    never picks up another topic's run. ``None`` = the whole chat.

    #1177, #1821: a run of another engine or session holds nothing up. One
    that hasn't reported its session yet may be this message's, unless it is in
    another ``project`` than the message.
    """
    from ..runner_bridge import running_task_is_live_idle

    for ref, task in running_tasks.items():
        if ref.channel_id != chat_id:
            continue
        if thread_filter is not None and not thread_filter(
            getattr(task, "thread_id", None)
        ):
            continue
        done = getattr(task, "done", None)
        if done is not None and done.is_set():
            continue
        if running_task_is_live_idle(task):
            continue
        if (getattr(task, "engine", None) or engine) != engine:
            continue
        session = getattr(task, "resume", None)
        if session is not None and session != token:
            continue
        other = getattr(getattr(task, "context", None), "project", None)
        if session is None and project and other and other != project:
            continue
        return ref
    return None


def _run_starting(task: Any) -> bool:
    """#1077: the run hasn't reported its session yet (``resume_ready``)."""
    ready = getattr(task, "resume_ready", None)
    return ready is not None and not ready.is_set()


def _should_notice(key: tuple[Any, ...]) -> bool:
    if key in _NOTICED:
        return False
    _NOTICED[key] = None
    while len(_NOTICED) > _NOTICE_CAP:
        _NOTICED.popitem(last=False)
    return True


async def _send(
    cfg: TelegramBridgeConfig,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    text: str,
    html: bool = False,
) -> None:
    try:
        await cfg.exec_cfg.transport.send(
            channel_id=chat_id,
            message=(
                RenderedMessage(text=text, extra={"parse_mode": "HTML"})
                if html
                else RenderedMessage(text=text)
            ),
            options=SendOptions(
                reply_to=MessageRef(
                    channel_id=chat_id, message_id=user_msg_id, thread_id=thread_id
                ),
                notify=False,
                thread_id=thread_id,
            ),
        )
    except Exception:  # noqa: BLE001 — a notice must never break dispatch
        logger.debug("steer.notice_failed", exc_info=True)


async def maybe_steer(
    cfg: TelegramBridgeConfig,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    topic_thread_id: int | None,
    prompt_text: str,
    engine: str,
    resume_token: ResumeToken | None,
    override: str | None,
    resolve_token: Callable[[], Awaitable[ResumeToken | None]] | None = None,
    running_tasks: Mapping[MessageRef, Any],
    chat_prefs: ChatPrefsStore | None,
    topic_store: TopicStateStore | None,
    run_options: Callable[[ResumeToken], Awaitable[object]] | None = None,
    run_cwd: Callable[[], Awaitable[Path | None]] | None = None,
    thread_filter: ThreadFilter | None = None,
    queued_ahead: Callable[[ResumeToken], bool] | None = None,
    received_at: float | None = None,
    sender_id: int | None = None,
    may_answer: bool = True,
    project: str | None = None,
    handled: Callable[[], None] = lambda: None,
) -> bool:
    """Steer ``prompt_text`` into the chat's live Claude session if the
    resolved follow-up mode says so. Returns True when it was written (the
    caller must not also queue it); False → carry on queueing.

    ``thread_filter`` scopes the "is a run busy here?" check behind the
    fallback notice to the sender's thread (#990); ``None`` = the whole chat.

    ``queued_ahead(token)`` (#1164): an earlier follow-up for that session is
    queued or held and hasn't run yet. Steering would put this one ahead of
    it, so (unless ``/steer`` asked for it explicitly) it queues behind.

    ``received_at`` (#1822): when the message arrived; one from before a plan
    was approved never joins the approved turn.

    ``sender_id`` (#1850): a steer that can answer the run's open question is
    refused, and handled (True), when a tap or typed answer of theirs would be.
    ``may_answer`` False (#1868): the message isn't meant for that question, so
    only an explicit ``/steer`` goes in while it is open.

    ``handled`` (#1948): called once the message is in or refused, before the
    reply about it, which can wait long for Telegram's send limit."""
    explicit = normalize_followup_mode(override)
    mode = explicit or await resolve_followup_mode(
        chat_id=chat_id,
        thread_id=topic_thread_id,
        chat_prefs=chat_prefs,
        topic_store=topic_store,
        default=getattr(cfg, "followup_mode", None),
    )
    if mode != "steer":
        return False
    if resume_token is None and resolve_token is not None:
        # Only looked up once steer is wanted — the queue path resolves the
        # session itself, so the common case pays nothing extra.
        resume_token = await resolve_token()

    target_engine = resume_token.engine if resume_token is not None else engine
    if target_engine in ("antigravity", "codex"):
        from ..utils.antigravity_argv import COMPACT_COMMAND, native_compact_prompt

        native = native_compact_prompt(prompt_text)
        # #964: Codex's is only the bare command (D6).
        if native is not None and (
            target_engine == "antigravity" or native == COMPACT_COMMAND
        ):
            # #1114: agy's /compact is a run of its own on the conversation;
            # injected into a running turn it would be text for the model.
            # It queues, like every command.
            logger.info("steer.skipped", chat_id=chat_id, reason="native_command")
            return False
    reason: FallbackReason | None = None
    session_id: str | None = None
    owner_live = False
    # #977: steering needs a live-session backend that can write mid-turn;
    # #981: or a steer-only target (Antigravity's gate, no live process).
    backend = steer_backend(target_engine)
    if backend is None or not backend.supports_steer:
        reason = "engine"
    elif resume_token is None or resume_token.is_continue or not resume_token.value:
        reason = "no_live"
    elif session_owned_elsewhere(target_engine, resume_token.value, chat_id, thread_id):
        # #1591: a session id typed or quoted from another chat never reaches
        # that chat's process, which runs under that chat's permission mode.
        reason = "other_chat"
        # #1676: only a live process makes this message wait; a stale owner
        # (that chat's run has ended) lets it run at once, with nothing to say.
        owner_live = backend.get(resume_token.value) is not None
    else:
        session_id = resume_token.value

    if session_id is not None and backend is not None:
        # Pending questions live in the engine-neutral registry (#960), not
        # in live-session state.
        from ..interactive.questions import (
            get_ask_question_flow_by_id,
            open_ask_requests,
        )
        from ..runner_bridge import asking_session_is

        # #1850: another run's question holds nothing up here.
        asked = partial(
            open_ask_requests,
            chat_id,
            thread_filter,
            partial(asking_session_is, session_id=session_id),
        )
        flows = map(get_ask_question_flow_by_id, asked())
        if any(flow is None or flow.steer_uuid is None for flow in flows):
            # The CLI is blocked on the question; an answer, not a steer, is
            # what it needs. Plain text already answered it upstream.
            logger.info("steer.skipped", chat_id=chat_id, reason="ask_pending")
            return False
        live = backend.get(session_id)
        if live is None:
            reason = "no_live"
        elif (
            explicit is None
            and queued_ahead is not None
            and resume_token is not None
            and queued_ahead(resume_token)
        ):
            # #1164: an earlier follow-up for this session is queued (or
            # held) and hasn't run; steering into the live run would put
            # this one ahead of it, so it queues behind it instead.
            reason = "queued"
        else:
            options: object = None
            has_options = run_options is not None
            if run_options is not None:
                try:
                    options = await run_options(resume_token)  # type: ignore[arg-type]
                except Exception:  # noqa: BLE001 — unknown options: let queue decide
                    logger.warning("steer.options_resolve_failed", exc_info=True)
                    return False
            cwd: Path | None = None
            if run_cwd is not None:
                try:
                    cwd = await run_cwd()
                except Exception:  # noqa: BLE001 — unresolvable: let queue decide
                    # #996: the queue path closes the live session and the
                    # resume reports the error.
                    logger.info("steer.fallback", chat_id=chat_id, reason="cwd_error")
                    return False
            from ..budget_gate import daily_gate

            if daily_gate(options) is not None:
                # #896: past the daily budget nothing new goes into the
                # session; the queue path refuses it (with Run anyway).
                logger.info("steer.fallback", chat_id=chat_id, reason="budget")
                return False
            # After the awaits above: a question can open during them.
            if explicit is None and not may_answer and asked():
                logger.info("steer.skipped", chat_id=chat_id, reason="not_an_answer")
                return False
            open_now = asked()
            for request_id in open_now:
                refusal = answer_refusal(
                    cfg, request_id, chat_id=chat_id, sender_id=sender_id
                ) or mode_refusal(request_id, chat_id=chat_id, message_id=user_msg_id)
                if refusal is not None:
                    handled()
                    await _send(
                        cfg,
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        thread_id=thread_id,
                        text=refusal,
                    )
                    return True
            from ..runner_bridge import (
                register_followup_anchor,
                settle_followup_anchor,
            )

            command_uuid = str(uuid.uuid4())
            # If the CLI runs the steer as its own turn (written after the
            # turn's last tool call, F6) that turn replies to this message.
            # Folded mid-turn, the runner reports it absorbed and the bridge
            # drops the anchor; if the session dies first, the run-end sweep
            # tells the user it wasn't run. #921: in flight until settled, so
            # that sweep can't claim it while the write is still undecided.
            register_followup_anchor(
                command_uuid,
                session_id=session_id,
                reply_to=MessageRef(
                    channel_id=chat_id, message_id=user_msg_id, thread_id=thread_id
                ),
                placeholder=None,
                in_flight=True,
                engine=backend.engine,
            )
            kwargs: dict[str, Any] = {"command_uuid": command_uuid}
            blocked: str | None = None
            if backend.engine == "codex":
                kwargs["known_questions"] = open_now
            if backend.engine == "codex" and open_now:
                from ..interactive.registry import request_stopping
                from .commands.ask_question import ANSWERS_NOT_SENT

                def may_write() -> bool:
                    # #1850: asked under the writer lock, as for the card's
                    # answer: the checks above came earlier.
                    nonlocal blocked
                    if any(map(request_stopping, open_now)):
                        blocked = ANSWERS_NOT_SENT
                    elif mode := stricter_than_turn(
                        chat_id,
                        thread_id,
                        backend.engine,
                        live.spawn_options,
                        user_msg_id,
                    ):
                        blocked = MODE_CHANGED_TEXT.format(mode)
                    return blocked is None

                kwargs["guard"] = may_write
            if has_options:
                kwargs["run_options"] = options
            if run_cwd is not None:
                kwargs["cwd"] = cwd  # #996
            if received_at is not None and backend.engine == "claude":
                kwargs["received_at"] = received_at  # #1822
            outcome: str | None = None
            try:
                outcome = await backend.steer(session_id, prompt_text, **kwargs)
            finally:
                # Exactly once on every exit: only a written line keeps its
                # anchor; any fallback (or exception) drops it.
                settle_followup_anchor(command_uuid, written=outcome in _WRITTEN)
            if outcome in _WRITTEN:
                mid_turn = outcome != "written_idle"
                logger.info(
                    "steer.written",
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    session_id=session_id,
                    command_uuid=command_uuid,
                    explicit=explicit is not None,
                    mid_turn=mid_turn,
                    text_len=len(prompt_text),
                )
                handled()
                if mid_turn:
                    # Only a line that joined a running turn was steered. Into
                    # an idle live session it is an ordinary follow-up: its own
                    # turn's progress/final replies to the message (#775).
                    await _send(
                        cfg,
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        thread_id=thread_id,
                        text=STEER_HELD_ACK
                        if outcome == "steered_held"
                        else STEERED_ACK,
                    )
                return True
            if blocked is not None:
                # Not queued: the turn waits for an answer, not a new prompt.
                logger.info("steer.skipped", chat_id=chat_id, reason="answer_blocked")
                handled()
                await _send(
                    cfg,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    thread_id=thread_id,
                    text=blocked,
                )
                return True
            if outcome == "result_pending":
                # #896: the session just went idle and its result hasn't been
                # budget-checked yet — the queue path waits for that check
                # and writes it as the next turn (or refuses it at the limit).
                logger.info("steer.fallback", chat_id=chat_id, reason="result_pending")
                return False
            if outcome in ("options_changed", "plan_pending", "plan_approved"):
                reason = outcome
            else:
                reason = "closing" if outcome == "window_closed" else "no_live"

    assert reason is not None
    active = _active_run_ref(
        running_tasks,
        chat_id,
        thread_filter,
        engine=target_engine,
        token=resume_token,
        project=project,
    )
    if (
        reason == "no_live"
        and target_engine == "antigravity"
        and active is not None
        and _run_starting(running_tasks[active])
    ):
        reason = "starting"
    logger.info(
        "steer.fallback",
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        reason=reason,
        engine=target_engine,
        explicit=explicit is not None,
        busy=active is not None,
    )
    if owner_live or reason in ("plan_pending", "plan_approved"):
        # #1676: queued behind the other chat's run even when this chat is idle.
        notify = True
    elif active is None:
        # Nothing to queue behind: the message simply runs, also for /steer
        # (#1821). An idle session whose settings changed says so itself.
        notify = False
    else:
        notify = explicit is not None or _should_notice(
            (chat_id, thread_id, reason, target_engine, active.message_id)
        )
    if notify:
        await _send(
            cfg,
            chat_id=chat_id,
            user_msg_id=user_msg_id,
            thread_id=thread_id,
            text=fallback_notice(reason, target_engine),
            html=notice_is_html(target_engine),
        )
    return False
