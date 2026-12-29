from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import anyio

from ...context import RunContext
from ...directives import DirectiveError
from ...transport_runtime import ResolvedMessage
from ...utils.error_display import DIRECTIVE_NEXT_STEP, error_reply
from .. import settings_barrier
from ..context import _merge_topic_context
from ..files import parse_file_command
from ..topic_state import TopicStateStore
from ..topics import _topic_key, _topics_chat_project
from ..types import TelegramIncomingMessage
from .file_transfer import (
    FILE_PUT_USAGE,
    PROMPT_NOT_SENT,
    _discard_saved,
    _format_file_put_failures,
    _handle_file_put_group,
    _save_file_put_group,
)
from .parse import _parse_slash_command
from .reply import make_reply

if TYPE_CHECKING:
    from ..bridge import TelegramBridgeConfig
    from ..chat_prefs import ChatPrefsStore


async def _handle_media_group(
    cfg: TelegramBridgeConfig,
    messages: Sequence[TelegramIncomingMessage],
    topic_store: TopicStateStore | None,
    run_prompt: Callable[
        [TelegramIncomingMessage, str, ResolvedMessage], Awaitable[None]
    ]
    | None = None,
    resolve_prompt: Callable[
        [TelegramIncomingMessage, str, RunContext | None],
        Awaitable[ResolvedMessage | None],
    ]
    | None = None,
    chat_prefs: ChatPrefsStore | None = None,
    settled_in_line: Callable[[TelegramIncomingMessage], Awaitable[tuple[bool, Any]]]
    | None = None,
) -> None:
    if not messages:
        return
    ordered = sorted(messages, key=lambda item: item.message_id)
    command_msg = next(
        (item for item in ordered if item.text.strip()),
        ordered[0],
    )
    reply = make_reply(cfg, command_msg)
    topic_key = _topic_key(command_msg, cfg) if topic_store is not None else None
    command_id, args_text = _parse_slash_command(command_msg.text)
    if (
        resolve_prompt is None
        or command_id == "file"
        or not cfg.files.auto_put
        or cfg.files.auto_put_mode != "prompt"
        or not command_msg.text.strip()
    ):
        # #1804: a /ctx set sent just before the album lands first. A caption
        # that is a prompt waits in ``resolve_prompt``. /new and /cancel can
        # drop it from either.
        if settled_in_line is None:
            await settings_barrier.wait_before(
                command_msg.chat_id, ordered[0].message_id
            )
        elif (await settled_in_line(command_msg))[0]:
            return
    # keep in sync with loop.py:build_message_context — same ambient-context
    # fallback ladder: topic-bound → chat_prefs chat-bound → topic-merged default.
    chat_project = _topics_chat_project(cfg, command_msg.chat_id)
    bound_context = (
        await topic_store.get_context(*topic_key)
        if topic_store is not None and topic_key is not None
        else None
    )
    chat_bound_context = None
    if chat_prefs is not None:
        chat_bound_context = await chat_prefs.get_context(command_msg.chat_id)
    if bound_context is not None:
        ambient_context = _merge_topic_context(
            chat_project=chat_project, bound=bound_context
        )
    elif chat_bound_context is not None:
        ambient_context = chat_bound_context
    else:
        ambient_context = _merge_topic_context(chat_project=chat_project, bound=None)
    if command_id == "file":
        command, rest, error = parse_file_command(args_text)
        if error is not None:
            await reply(text=error)
            return
        if command == "put":
            await _handle_file_put_group(
                cfg,
                command_msg,
                rest,
                ordered,
                ambient_context,
                topic_store,
            )
            return
    if cfg.files.enabled and cfg.files.auto_put:
        caption_text = command_msg.text.strip()
        if cfg.files.auto_put_mode == "prompt" and caption_text:
            if resolve_prompt is None:
                try:
                    resolved = cfg.runtime.resolve_message(
                        text=caption_text,
                        reply_text=command_msg.routing_reply_text,
                        ambient_context=ambient_context,
                        chat_id=command_msg.chat_id,
                    )
                except DirectiveError as exc:
                    await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
                    return
            else:
                resolved = await resolve_prompt(
                    command_msg, caption_text, ambient_context
                )
            if resolved is None:
                return
            saved_group = await _save_file_put_group(
                cfg,
                command_msg,
                "",
                ordered,
                resolved.context,
                topic_store,
            )
            if saved_group is None:
                if resolved.prompt.strip():
                    await reply(text=PROMPT_NOT_SENT)
                return
            if not saved_group.saved:
                failure_text = _format_file_put_failures(saved_group.failed)
                text = "failed to upload files."
                if failure_text is not None:
                    text = f"{text}\n\n{failure_text}"
                if resolved.prompt.strip():
                    text = f"{text}\n\n{PROMPT_NOT_SENT}"
                await reply(text=text)
                return
            if saved_group.failed:
                failure_text = _format_file_put_failures(saved_group.failed)
                if failure_text is not None:
                    try:
                        await reply(
                            text=f"some files failed to upload.\n\n{failure_text}"
                        )
                    except anyio.get_cancelled_exc_class():
                        _discard_saved(saved_group.saved)
                        raise
            if run_prompt is None:
                await reply(text=FILE_PUT_USAGE)
                return
            paths = [
                item.rel_path.as_posix()
                for item in saved_group.saved
                if item.rel_path is not None
            ]
            files_text = "\n".join(f"- {path}" for path in paths)
            prompt_base = resolved.prompt
            annotation = f"[uploaded files]\n{files_text}"
            if prompt_base and prompt_base.strip():
                prompt = f"{prompt_base}\n\n{annotation}"
            else:
                prompt = annotation
            await run_prompt(command_msg, prompt, resolved)
            return
        await _handle_file_put_group(
            cfg,
            command_msg,
            "",
            ordered,
            ambient_context,
            topic_store,
        )
        return
    await reply(text=FILE_PUT_USAGE)
