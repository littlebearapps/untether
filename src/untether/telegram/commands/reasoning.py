from __future__ import annotations

from typing import TYPE_CHECKING

from ...context import RunContext
from ...logging import get_logger
from ...utils.error_display import NO_CONFIG_PATH
from ..chat_prefs import ChatPrefsStore
from ..engine_overrides import (
    FREE_FORM_REASONING_ENGINES,
    reasoning_level_allowed,
    resolve_override_value,
    with_override,
)
from ..files import split_command_args
from ..topic_state import TopicStateStore
from ..topics import _topic_key
from ..types import TelegramIncomingMessage
from .config import model_reasoning_levels
from .overrides import (
    ENGINE_SOURCE_LABELS,
    OVERRIDE_SOURCE_LABELS,
    apply_engine_override,
    parse_set_args,
    require_admin_or_private,
    resolve_engine_selection,
)
from .reply import make_reply

if TYPE_CHECKING:
    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)

REASONING_USAGE = (
    "usage: `/reasoning`, `/reasoning set <level>`, "
    "`/reasoning set <engine> <level>`, or `/reasoning clear [engine]`"
)

# #1519: OpenCode variants depend on the provider and model.
_FREE_FORM_LINE = (
    "suggested levels: {levels}\n"
    "Variant names depend on the provider and model; any other name your "
    "model defines also works (no spaces, can't start with a dash)."
)


def _levels_line(engine: str, levels: tuple[str, ...], known: bool) -> str:
    listed = ", ".join(levels)
    if engine in FREE_FORM_REASONING_ENGINES:
        return _FREE_FORM_LINE.format(levels=listed)
    if not levels:
        return "this model has a fixed level, so there is none to set."
    line = f"available levels: {listed}"
    if not known:
        line += (
            "\nCouldn't check which levels this model supports, so these are "
            "the usual ones."
        )
    return line


async def _handle_reasoning_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
    chat_prefs: ChatPrefsStore | None,
    *,
    resolved_scope: str | None = None,
    scope_chat_ids: frozenset[int] | None = None,
) -> None:
    reply = make_reply(cfg, msg)
    tkey = (
        _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
        if topic_store is not None
        else None
    )
    tokens = split_command_args(args_text)
    action = tokens[0].lower() if tokens else "show"
    engine_ids = {engine.lower() for engine in cfg.runtime.engine_ids}

    async def _levels_here(engine: str) -> tuple[tuple[str, ...], bool]:
        """The levels of the model a plain message here runs on *engine*."""
        topic_override = chat_override = None
        if tkey is not None and topic_store is not None:
            topic_override = await topic_store.get_engine_override(
                tkey[0], tkey[1], engine
            )
        if chat_prefs is not None:
            chat_override = await chat_prefs.get_engine_override(msg.chat_id, engine)
        model = resolve_override_value(
            topic_override=topic_override, chat_override=chat_override, field="model"
        ).value
        return await model_reasoning_levels(
            cfg.runtime,
            engine,
            model,
            context=ambient_context,
            chat_id=msg.chat_id,
        )

    if action in {"show", ""}:
        selection = await resolve_engine_selection(
            cfg,
            msg,
            ambient_context=ambient_context,
            topic_store=topic_store,
            chat_prefs=chat_prefs,
            topic_key=tkey,
        )
        if selection is None:
            return
        engine, engine_source = selection
        topic_override = None
        if tkey is not None and topic_store is not None:
            topic_override = await topic_store.get_engine_override(
                tkey[0], tkey[1], engine
            )
        chat_override = None
        if chat_prefs is not None:
            chat_override = await chat_prefs.get_engine_override(msg.chat_id, engine)
        resolution = resolve_override_value(
            topic_override=topic_override,
            chat_override=chat_override,
            field="reasoning",
        )
        engine_line = f"engine: {engine} ({ENGINE_SOURCE_LABELS[engine_source]})"
        reasoning_value = resolution.value or "default"
        reasoning_line = (
            f"reasoning: **{reasoning_value}** "
            f"({OVERRIDE_SOURCE_LABELS[resolution.source]})"
        )
        topic_label = resolution.topic_value or "none"
        if tkey is None:
            topic_label = "none"
        chat_label = (
            "unavailable" if chat_prefs is None else resolution.chat_value or "none"
        )
        defaults_line = f"defaults: topic: {topic_label}, chat: {chat_label}"
        levels, known = await _levels_here(engine)
        available_line = _levels_line(engine, levels, known)
        await reply(
            text="\n\n".join(
                [engine_line, reasoning_line, defaults_line, available_line]
            )
        )
        return

    if action == "set":
        engine_arg, level = parse_set_args(tokens, engine_ids=engine_ids)
        if level is None:
            await reply(text=REASONING_USAGE)
            return
        if not await require_admin_or_private(
            cfg,
            msg,
            missing_sender="cannot verify sender for reasoning overrides.",
            failed_member="failed to verify reasoning override permissions.",
            denied="changing reasoning overrides is restricted to group admins.",
        ):
            return
        if engine_arg is None:
            selection = await resolve_engine_selection(
                cfg,
                msg,
                ambient_context=ambient_context,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                topic_key=tkey,
            )
            if selection is None:
                return
            engine, _ = selection
        else:
            engine = engine_arg
            if engine not in engine_ids:
                available = cfg.runtime.available_engines_text(code=True)
                await reply(
                    text=f"unknown engine `{engine}`.\navailable engines: {available}"
                )
                return
        normalized_level = level.strip().lower()
        levels, known = await _levels_here(engine)
        in_vocabulary = reasoning_level_allowed(engine, normalized_level)
        if not in_vocabulary or (
            engine not in FREE_FORM_REASONING_ENGINES and normalized_level not in levels
        ):
            problem = (
                f"reasoning level `{normalized_level}` isn't available for this model."
                if in_vocabulary
                else f"unknown reasoning level `{level}`."
            )
            await reply(text=f"{problem}\n{_levels_line(engine, levels, known)}")
            return
        try:
            scope = await apply_engine_override(
                reply=reply,
                tkey=tkey,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                chat_id=msg.chat_id,
                engine=engine,
                update=lambda current: with_override(
                    current, reasoning=normalized_level
                ),
                topic_unavailable="topic reasoning overrides are unavailable.",
                chat_unavailable=f"chat reasoning overrides are unavailable {NO_CONFIG_PATH}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "reasoning.override.failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            await reply(text="failed to apply reasoning override.")
            return
        if scope is None:
            return
        logger.info(
            "reasoning.set",
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            engine=engine,
            reasoning_level=normalized_level,
            scope=scope,
            command="reasoning",
        )
        if scope == "topic":
            await reply(
                text=(
                    f"topic reasoning override **set to** `{normalized_level}` "
                    f"for `{engine}`.\n"
                    "If you want a clean start on the new setting, run `/new`."
                )
            )
            return
        await reply(
            text=(
                f"chat reasoning override **set to** `{normalized_level}` for `{engine}`.\n"
                "If you want a clean start on the new setting, run `/new`."
            )
        )
        return

    if action == "clear":
        engine = None
        if len(tokens) > 2:
            await reply(text=REASONING_USAGE)
            return
        if len(tokens) == 2:
            engine = tokens[1].strip().lower() or None
        if not await require_admin_or_private(
            cfg,
            msg,
            missing_sender="cannot verify sender for reasoning overrides.",
            failed_member="failed to verify reasoning override permissions.",
            denied="changing reasoning overrides is restricted to group admins.",
        ):
            return
        if engine is None:
            selection = await resolve_engine_selection(
                cfg,
                msg,
                ambient_context=ambient_context,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                topic_key=tkey,
            )
            if selection is None:
                return
            engine, _ = selection
        if engine not in engine_ids:
            available = cfg.runtime.available_engines_text(code=True)
            await reply(
                text=f"unknown engine `{engine}`.\navailable engines: {available}"
            )
            return
        try:
            scope = await apply_engine_override(
                reply=reply,
                tkey=tkey,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                chat_id=msg.chat_id,
                engine=engine,
                update=lambda current: with_override(current, reasoning=None),
                topic_unavailable="topic reasoning overrides are unavailable.",
                chat_unavailable=f"chat reasoning overrides are unavailable {NO_CONFIG_PATH}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "reasoning.override.failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            await reply(text="failed to clear reasoning override.")
            return
        if scope is None:
            return
        logger.info(
            "reasoning.cleared",
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            engine=engine,
            scope=scope,
        )
        if scope == "topic":
            await reply(
                text="topic reasoning override **cleared** (using chat default)."
            )
            return
        await reply(text="chat reasoning override **cleared**.")
        return

    await reply(text=REASONING_USAGE)
