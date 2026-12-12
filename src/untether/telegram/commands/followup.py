"""``/steer`` and ``/queue`` (#775).

- ``/steer <text>`` / ``/queue <text>`` override the follow-up mode for one
  message. The Telegram loop intercepts these before command dispatch and
  sends ``<text>`` down the normal prompt path with the override attached
  (see :mod:`untether.telegram.steer`).
- Bare ``/steer`` / ``/queue`` set the default for this topic (in a forum
  topic) or chat, and reply with the new state. The loop routes these to
  :func:`handle_followup_default_command` (topic-aware); the entry-point
  backends below exist so both commands appear in the Telegram command menu,
  and fall back to the chat-level default if reached directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...commands import CommandBackend, CommandContext, CommandResult
from ...logging import get_logger
from ...utils.error_display import NO_CONFIG_PATH
from ..chat_prefs import ChatPrefsStore, shared_prefs_store
from ..followup_mode import FollowupMode, resolve_followup_mode
from ..topic_state import TopicStateStore
from ..topics import _topic_key
from ..types import TelegramIncomingMessage
from .overrides import check_admin_or_private
from .reply import make_reply

if TYPE_CHECKING:
    from ...context import RunContext
    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)

_DESCRIPTIONS: dict[FollowupMode, str] = {
    "steer": (
        "messages sent while a run is working go straight into it — "
        "the agent picks them up at its next step."
    ),
    "queue": "messages sent while a run is working wait until it finishes.",
}


def followup_state_text(
    mode: FollowupMode, *, scope: str, engine: str | None = None
) -> str:
    other = "queue" if mode == "steer" else "steer"
    lines = [
        f"follow-up mode **set to** `{mode}` ({scope}) — {_DESCRIPTIONS[mode]}",
        f"one-off: `/{other} <text>` · switch: `/{other}`",
    ]
    if mode == "steer" and engine == "antigravity":
        from ..engine_overrides import ask_questions_supported

        # #981: agy steers through Untether's agy plugin.
        if not ask_questions_supported(engine):
            lines.append(
                "note: Antigravity steers once Untether's agy plugin is installed"
                " on the host (`untether agy-gate install`); until then its runs"
                " queue follow-ups."
            )
    elif mode == "steer" and engine == "codex":
        from ...live_sessions import live_backend

        # #1444: Codex steers on the app-server transport only (#964).
        backend = live_backend("codex")
        if backend is None or not backend.supports_steer:
            lines.append(
                "note: Codex steers on the app-server transport"
                ' (`transport = "app-server"` under `[engines.codex]`); on exec'
                " its runs queue follow-ups."
            )
    elif mode == "steer" and engine is not None and engine != "claude":
        lines.append(
            "note: steer works on Claude Code, Codex (app-server) and Antigravity"
            f" only — {engine} runs still queue follow-ups."
        )
    return "\n\n".join(lines)


async def handle_followup_default_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    command_id: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
    chat_prefs: ChatPrefsStore | None,
    *,
    scope_chat_ids: frozenset[int] | None = None,
) -> None:
    """Bare ``/steer`` / ``/queue``: set the default here and show it."""
    from ..engine_defaults import resolve_engine_for_message

    reply = make_reply(cfg, msg)
    mode: FollowupMode = "steer" if command_id == "steer" else "queue"
    decision = await check_admin_or_private(
        cfg,
        msg,
        missing_sender="cannot verify sender for follow-up settings.",
        failed_member="failed to verify follow-up permissions.",
        denied="changing the follow-up mode is restricted to group admins.",
    )
    if not decision.allowed:
        await reply(text=decision.error_text or "not allowed.")
        return
    tkey = (
        _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
        if topic_store is not None
        else None
    )
    if tkey is not None and topic_store is not None:
        await topic_store.set_followup_mode(tkey[0], tkey[1], mode)
        scope = "this topic"
    elif chat_prefs is not None:
        await chat_prefs.set_followup_mode(msg.chat_id, mode)
        scope = "this chat"
    else:
        await reply(text=f"follow-up settings are unavailable {NO_CONFIG_PATH}")
        return
    engine = None
    try:
        # #1174: as /agent does, so a chat bound by `[projects.*] chat_id`
        # (topics off) names its project's engine, not the global default.
        resolved = cfg.runtime.resolve_message(
            text="",
            reply_text=msg.routing_reply_text,
            ambient_context=ambient_context,
            chat_id=msg.chat_id,
        )
        engine = (
            await resolve_engine_for_message(
                runtime=cfg.runtime,
                context=resolved.context,
                explicit_engine=None,
                chat_id=msg.chat_id,
                topic_key=tkey,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
            )
        ).engine
    except Exception:  # noqa: BLE001 — the notice is decoration only
        logger.debug("followup.engine_resolve_failed", exc_info=True)
    logger.info(
        "followup.set",
        chat_id=msg.chat_id,
        sender_id=msg.sender_id,
        thread_id=tkey[1] if tkey is not None else None,
        mode=mode,
    )
    await reply(text=followup_state_text(mode, scope=scope, engine=engine))


class FollowupCommand:
    """Entry-point backend for ``/steer`` / ``/queue`` (command menu +
    chat-level fallback; the Telegram loop normally handles both first)."""

    def __init__(self, mode: FollowupMode, description: str) -> None:
        self.id = mode
        self.description = description
        self._mode: FollowupMode = mode

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        if ctx.args_text.strip():
            # Reached only if the loop didn't intercept (non-Telegram
            # transport): there is no live run to steer from here.
            return CommandResult(
                text=f"`/{self._mode} <text>` is only available in Telegram chats.",
                notify=False,
            )
        if ctx.config_path is None:
            return CommandResult(
                text=f"follow-up settings are unavailable {NO_CONFIG_PATH}",
                notify=False,
            )
        prefs = shared_prefs_store(ctx.config_path)
        await prefs.set_followup_mode(ctx.message.channel_id, self._mode)
        logger.info(
            "followup.set",
            chat_id=ctx.message.channel_id,
            sender_id=ctx.message.sender_id,
            thread_id=None,
            mode=self._mode,
        )
        resolved = await resolve_followup_mode(
            chat_id=ctx.message.channel_id,
            thread_id=None,
            chat_prefs=prefs,
            topic_store=None,
        )
        return CommandResult(
            text=followup_state_text(resolved, scope="this chat"), notify=False
        )


STEER_BACKEND: CommandBackend = FollowupCommand(
    "steer", "Steer: send into the running Claude turn (or set the default)"
)
QUEUE_BACKEND: CommandBackend = FollowupCommand(
    "queue", "Queue: wait for the running turn (or set the default)"
)
