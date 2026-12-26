from __future__ import annotations

from typing import TYPE_CHECKING

from ...context import RunContext
from ...logging import get_logger
from ...utils.engine_argv import model_problem, safe_preview
from ...utils.error_display import NO_CONFIG_PATH, redact_url_secrets
from ..chat_prefs import ChatPrefsStore
from ..engine_overrides import resolve_override_value, with_override
from ..files import split_command_args
from ..topic_state import TopicStateStore
from ..topics import _topic_key
from ..types import TelegramIncomingMessage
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

MODEL_USAGE = (
    "usage: `/model`, `/model set <model>`, "
    "`/model set <engine> <model>`, or `/model clear [engine]`"
)


async def _remaining_model(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    engine: str,
    *,
    tkey: tuple[int, int] | None,
    topic_store: TopicStateStore | None,
    chat_prefs: ChatPrefsStore | None,
) -> tuple[str, str] | None:
    """``(source label, model)`` Untether passes to *engine* once an override
    is cleared — a remaining override, else the engine's configured model —
    or None when it passes no model at all (#998)."""
    topic_override = None
    if tkey is not None and topic_store is not None:
        topic_override = await topic_store.get_engine_override(tkey[0], tkey[1], engine)
    chat_override = None
    if chat_prefs is not None:
        chat_override = await chat_prefs.get_engine_override(msg.chat_id, engine)
    resolution = resolve_override_value(
        topic_override=topic_override, chat_override=chat_override, field="model"
    )
    if resolution.value:
        label = (
            "topic override"
            if resolution.source == "topic_override"
            else "chat override"
        )
        return (label, resolution.value)
    try:
        runner = cfg.runtime.resolve_runner(
            resume_token=None, engine_override=engine
        ).runner
    except Exception:  # noqa: BLE001 — a reply line must never break /model
        return None
    configured = getattr(runner, "model", None)
    if isinstance(configured, str) and configured:
        return ("configured default", configured)
    return None


# `/model set` and `/model clear` (#1155) offer the same way to a clean start:
# a resumed session can keep the model it was using. Pi stores it in its
# session file; Claude Code documents it ("Which model a resumed session
# uses" in its model-config docs, #1445).
_NEW_SESSION_HINT = "If you want a clean start on the new model, run `/new`."
_KEEPS_RESUMED_MODEL = frozenset({"claude", "pi"})


def _uses_codex_config_model(cfg: TelegramBridgeConfig, engine: str) -> bool:
    """#1747 / #1369: with no override, a resumed Codex thread runs on the
    model in Codex's own config, on both transports. Not with a ``--model`` or
    ``--profile`` in ``extra_args``, which Untether leaves alone."""
    from ...runners.codex import CodexRunner

    try:
        runner = cfg.runtime.resolve_runner(
            resume_token=None, engine_override=engine
        ).runner
    except Exception:  # noqa: BLE001 — a reply line must never break /model
        return False
    return isinstance(runner, CodexRunner) and not runner.model_in_extra_args()


def _after_clear_line(
    engine: str, remaining: tuple[str, str] | None, *, codex_config: bool = False
) -> str:
    """#998: what the next run gets. Every runner passes a model it knows on
    resumed runs too; with none, the engine decides and a resumed session can
    keep the cleared model (Claude Code 2.1.296 and Pi 0.78.0 do), so the
    only sure way back to the engine's default is a fresh session."""
    if remaining is not None:
        label, model = remaining
        return (
            f"From the next run Untether passes the {label} "
            f"`{redact_url_secrets(model)}`.\n"
            f"{_NEW_SESSION_HINT}"
        )
    if codex_config:
        return (
            f"Untether no longer chooses a model for `{engine}`. The next run goes "
            "back to the model in Codex's own config, in this session too, unless "
            "that model isn't set or can't be read. The session may then keep the "
            "model it was using: run `/new` to start fresh on Codex's default."
        )
    # #1445: Claude Code and Pi keep it for sure; other engines aren't
    # documented.
    stays = "stays" if engine in _KEEPS_RESUMED_MODEL else "may stay"
    return (
        f"Untether no longer chooses a model for `{engine}`, and a resumed "
        f"session {stays} on the model it was using. Run `/new` to start a "
        "fresh session on the engine's default."
    )


async def _handle_model_command(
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
            field="model",
        )
        engine_line = f"engine: {engine} ({ENGINE_SOURCE_LABELS[engine_source]})"
        # #1161: a URL-shaped model is shown without its secrets (the stored
        # value is unchanged).
        model_value = redact_url_secrets(resolution.value or "default")
        model_line = (
            f"model: **{model_value}** ({OVERRIDE_SOURCE_LABELS[resolution.source]})"
        )
        topic_label = redact_url_secrets(resolution.topic_value or "none")
        if tkey is None:
            topic_label = "none"
        chat_label = (
            "unavailable"
            if chat_prefs is None
            else redact_url_secrets(resolution.chat_value or "none")
        )
        defaults_line = f"defaults: topic: {topic_label}, chat: {chat_label}"
        # #1165: only engines that can run; missing ones as "not installed".
        available_line = f"available engines: {cfg.runtime.available_engines_text()}"
        await reply(
            text="\n\n".join([engine_line, model_line, defaults_line, available_line])
        )
        return

    if action == "set":
        engine_arg, model = parse_set_args(tokens, engine_ids=engine_ids)
        if model is None:
            await reply(text=MODEL_USAGE)
            return
        # #1034: the value becomes part of an engine CLI's argv. Refuse one
        # that could read as a flag before it is stored (never echoed back).
        problem = model_problem(model)
        if problem is not None:
            logger.warning(
                "model.set.invalid",
                chat_id=msg.chat_id,
                preview=safe_preview(model),
                command="model",
            )
            await reply(text=f"invalid model: a model id {problem}.\n\n{MODEL_USAGE}")
            return
        if not await require_admin_or_private(
            cfg,
            msg,
            missing_sender="cannot verify sender for model overrides.",
            failed_member="failed to verify model override permissions.",
            denied="changing model overrides is restricted to group admins.",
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
        try:
            scope = await apply_engine_override(
                reply=reply,
                tkey=tkey,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                chat_id=msg.chat_id,
                engine=engine,
                update=lambda current: with_override(current, model=model),
                topic_unavailable="topic model overrides are unavailable.",
                chat_unavailable=f"chat model overrides are unavailable {NO_CONFIG_PATH}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "model.override.failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            await reply(text="failed to apply model override.")
            return
        if scope is None:
            return
        logger.info(
            "model.set",
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            engine=engine,
            model=model,
            scope=scope,
            command="model",
        )
        shown = redact_url_secrets(model)  # #1161
        await reply(
            text=(
                f"{scope} model override **set to** `{shown}` for `{engine}`.\n"
                f"{_NEW_SESSION_HINT}"
            )
        )
        return

    if action == "clear":
        engine = None
        if len(tokens) > 2:
            await reply(text=MODEL_USAGE)
            return
        if len(tokens) == 2:
            engine = tokens[1].strip().lower() or None
        if not await require_admin_or_private(
            cfg,
            msg,
            missing_sender="cannot verify sender for model overrides.",
            failed_member="failed to verify model override permissions.",
            denied="changing model overrides is restricted to group admins.",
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
                update=lambda current: with_override(current, model=None),
                topic_unavailable="topic model overrides are unavailable.",
                chat_unavailable=f"chat model overrides are unavailable {NO_CONFIG_PATH}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "model.override.failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            await reply(text="failed to clear model override.")
            return
        if scope is None:
            return
        logger.info(
            "model.cleared",
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            engine=engine,
            scope=scope,
        )
        remaining = await _remaining_model(
            cfg, msg, engine, tkey=tkey, topic_store=topic_store, chat_prefs=chat_prefs
        )
        await reply(
            text=(
                f"{scope} model override **cleared** for `{engine}`.\n"
                + _after_clear_line(
                    engine,
                    remaining,
                    codex_config=_uses_codex_config_model(cfg, engine),
                )
            )
        )
        return

    await reply(text=MODEL_USAGE)
