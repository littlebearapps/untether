"""Shared helper for resolving the effective engine in a chat."""

from __future__ import annotations

from ...commands import CommandContext


async def resolve_effective_engine(ctx: CommandContext) -> str:
    """The engine a plain prompt here would run with.

    Resolution order: topic or chat ``/agent`` → the default of the project
    (``/ctx`` of the topic or chat, else the chat's own or ``default_project``) →
    global default. #1296:
    the dispatch has looked up the first two for typed commands.
    """
    from ..chat_prefs import shared_prefs_store

    chat_id = ctx.message.channel_id
    global_default = ctx.runtime.default_engine
    if ctx.default_engine_override is not None:
        return ctx.default_engine_override

    chat_override = None
    if ctx.config_path is not None:
        prefs = shared_prefs_store(ctx.config_path)
        chat_override = await prefs.get_default_engine(chat_id)

    if chat_override is not None:
        return chat_override

    project_default = None
    context = ctx.runtime.resolve_message(
        text="",
        reply_text=None,
        ambient_context=ctx.ambient_context,
        chat_id=chat_id,
    ).context
    if context is not None:
        project_default = ctx.runtime.project_default_engine(context)

    return project_default if project_default is not None else global_default
