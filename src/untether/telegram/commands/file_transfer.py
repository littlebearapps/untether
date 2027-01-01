from __future__ import annotations

import os
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import anyio
import anyio.lowlevel

from ...config import ConfigError
from ...context import RunContext
from ...directives import DirectiveError
from ...logging import get_logger
from ...transport_runtime import ResolvedMessage
from ...utils.error_display import DIRECTIVE_NEXT_STEP, RUN_CWD_NEXT_STEP, error_reply
from .. import arrival_order
from ..context import _format_context
from ..files import (
    PathAccess,
    ZipTooLargeError,
    check_path_access,
    deduplicate_target,
    default_upload_name,
    default_upload_path,
    deny_reason,
    find_identical_file,
    format_bytes,
    normalize_relative_path,
    parse_file_command,
    parse_file_prompt,
    upload_name_siblings,
    write_bytes_atomic,
    zip_directory,
)
from ..reply_context import neutralise_controls
from ..topic_state import TopicStateStore
from ..topics import _maybe_update_topic_context, _topic_key
from ..types import TelegramDocument, TelegramIncomingMessage
from .reply import make_reply

if TYPE_CHECKING:
    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)

FILE_PUT_USAGE = "usage: `/file put <path>`"
FILE_GET_USAGE = "usage: `/file get <path>`"
# #1365: a caption prompt whose file couldn't be saved is never run.
PROMPT_NOT_SENT = "your message wasn't sent either. Send the file again with it."


@dataclass(slots=True)
class _FilePutPlan:
    resolved: ResolvedMessage
    run_root: Path
    path_value: str | None
    force: bool


@dataclass(slots=True, weakref_slot=True)
class _FilePutResult:
    name: str
    rel_path: Path | None
    size: int | None
    error: str | None
    # True when an identical file was already there and nothing was written
    # (#1031); ``rel_path`` is then that existing file.
    reused: bool = False
    # The new file (None: written over another, ``--force``) as it was written.
    created: Path | None = None
    stamp: tuple[int, int] | None = None
    # The uploads that reused it since.
    reuses: list[_FilePutResult] = field(default_factory=list)


# #1914: the last upload that wrote a file, while it matters.
_OWNER: WeakValueDictionary[Path, _FilePutResult] = WeakValueDictionary()


@dataclass(slots=True)
class _SavedFilePut:
    context: RunContext | None
    rel_path: Path
    size: int
    reused: bool = False


@dataclass(slots=True)
class _SavedFilePutGroup:
    context: RunContext | None
    base_dir: Path | None
    saved: list[_FilePutResult]
    failed: list[_FilePutResult]


def _log_path_denied(direction: str, requested: Path, check: PathAccess) -> None:
    """Log a deny-glob refusal (#390). Relative paths only, never absolute.

    Deliberately not ``file_transfer.denied`` (watcher-tracked): this is
    user-initiated policy enforcement, not a defect. WARNING only when a
    symlink was involved.
    """
    log = logger.warning if check.via_symlink else logger.info
    log(
        "file_transfer.path_denied",
        direction=direction,
        rule=check.rule,
        reason=check.reason,
        via_symlink=check.via_symlink,
        requested=requested.as_posix(),
        resolved=check.resolved.as_posix() if check.resolved is not None else None,
    )


def _path_access_error(
    direction: str, requested: Path, check: PathAccess, *, kind: str
) -> str:
    """Map a refused :func:`check_path_access` result to the reply text."""
    if check.reason in {"denied", "hidden"}:
        _log_path_denied(direction, requested, check)
        # Code spans: replies are rendered as Markdown, so a glob such as
        # ``**/.ssh/**`` would otherwise lose its ``**`` pairs to bold.
        rule = f"`{check.rule}`" if check.rule is not None else "hidden path"
        text = f"path denied by rule: {rule}"
        if check.via_symlink and check.resolved is not None:
            text = f"{text} (resolves to `{check.resolved.as_posix()}`)"
        return text
    if check.reason == "unresolvable":
        return f"{kind} path could not be resolved (symlink loop?)."
    return f"{kind} path escapes the repo root."


def resolve_file_put_paths(
    plan: _FilePutPlan,
    *,
    cfg: TelegramBridgeConfig,
    require_dir: bool,
) -> tuple[Path | None, Path | None, str | None]:
    path_value = plan.path_value
    if not path_value:
        return None, None, None
    if require_dir or path_value.endswith("/"):
        base_dir = normalize_relative_path(path_value)
        if base_dir is None:
            return None, None, "invalid upload path."
        # #390: deny on the requested *and* the symlink-resolved path. Still
        # returns the requested dir; the per-file check in
        # ``_save_document_payload`` is authoritative (dir-level globs such
        # as ``**/.ssh/**`` only match the directory's children).
        check = check_path_access(plan.run_root, base_dir, cfg.files.deny_globs)
        if not check.ok or check.target is None:
            return (
                None,
                None,
                _path_access_error("put", base_dir, check, kind="upload"),
            )
        if os.path.exists(check.target) and not check.target.is_dir():
            return None, None, "upload path is a file."
        return base_dir, None, None
    rel_path = normalize_relative_path(path_value)
    if rel_path is None:
        return None, None, "invalid upload path."
    return None, rel_path, None


async def _check_file_permissions(
    cfg: TelegramBridgeConfig, msg: TelegramIncomingMessage
) -> bool:
    reply = make_reply(cfg, msg)
    sender_id = msg.sender_id
    if sender_id is None:
        await reply(text="cannot verify sender for file transfer.")
        return False
    if cfg.files.allowed_user_ids:
        if sender_id not in cfg.files.allowed_user_ids:
            logger.warning(
                "file_transfer.denied",
                reason="user_not_allowed",
                user_id=sender_id,
                chat_id=msg.chat_id,
            )
            await reply(text="file transfer is not allowed for this user.")
            return False
        return True
    if msg.is_private:
        return True
    member = await cfg.bot.get_chat_member(msg.chat_id, sender_id)
    if member is None:
        logger.warning(
            "file_transfer.denied",
            reason="member_fetch_failed",
            user_id=sender_id,
            chat_id=msg.chat_id,
        )
        await reply(text="failed to verify file transfer permissions.")
        return False
    if member.status in {"creator", "administrator"}:
        return True
    logger.warning(
        "file_transfer.denied",
        reason="not_admin",
        user_id=sender_id,
        chat_id=msg.chat_id,
        member_status=member.status,
    )
    await reply(text="file transfer is restricted to group admins.")
    return False


async def _prepare_file_put_plan(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> _FilePutPlan | None:
    reply = make_reply(cfg, msg)
    if not await _check_file_permissions(cfg, msg):
        return None
    try:
        resolved = cfg.runtime.resolve_message(
            text=args_text,
            reply_text=msg.routing_reply_text,
            ambient_context=ambient_context,
            chat_id=msg.chat_id,
        )
    except DirectiveError as exc:
        await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
        return None
    topic_key = _topic_key(msg, cfg) if topic_store is not None else None
    await _maybe_update_topic_context(
        cfg=cfg,
        msg=msg,
        topic_store=topic_store,
        topic_key=topic_key,
        context=resolved.context,
        context_source=resolved.context_source,
    )
    if resolved.context is None or resolved.context.project is None:
        await reply(text="no project context available for file upload.")
        return None
    try:
        # #1298: off the event loop (a branch context may add a worktree).
        run_root = await anyio.to_thread.run_sync(
            cfg.runtime.resolve_run_cwd, resolved.context
        )
    except ConfigError as exc:
        await reply(text=error_reply(exc, RUN_CWD_NEXT_STEP, keep_paths=True))
        return None
    if run_root is None:
        await reply(text="no project context available for file upload.")
        return None
    path_value, force, error = parse_file_prompt(resolved.prompt, allow_empty=True)
    if error is not None:
        await reply(text=error)
        return None
    return _FilePutPlan(
        resolved=resolved,
        run_root=run_root,
        path_value=path_value,
        force=force,
    )


def _format_file_put_failures(failed: Sequence[_FilePutResult]) -> str | None:
    if not failed:
        return None
    errors = ", ".join(
        f"`{item.name}` ({item.error})" for item in failed if item.error is not None
    )
    if not errors:
        return None
    return f"failed: {errors}"


async def _save_document_payload(
    cfg: TelegramBridgeConfig,
    *,
    document: TelegramDocument,
    run_root: Path,
    rel_path: Path | None,
    base_dir: Path | None,
    force: bool,
) -> _FilePutResult:
    name = default_upload_name(document.file_name, None)
    if (
        document.file_size is not None
        and document.file_size > cfg.files.max_upload_bytes
    ):
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error="file is too large to upload.",
        )
    file_info = await cfg.bot.get_file(document.file_id)
    if file_info is None:
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error="couldn't get the file from Telegram, so it wasn't saved.",
        )
    file_path = file_info.file_path
    name = default_upload_name(document.file_name, file_path)
    resolved_path = rel_path
    if resolved_path is None:
        if base_dir is None:
            resolved_path = default_upload_path(
                cfg.files.uploads_dir, document.file_name, file_path
            )
        else:
            resolved_path = base_dir / name
    # #390: check deny globs on the requested path and on where it resolves
    # after following symlinks, so an in-root link (``docs/x -> .git/hooks``,
    # ``cfg.txt -> .env``) can't route an upload past them. Runs before any
    # download, so a refused upload costs no bandwidth.
    check = check_path_access(run_root, resolved_path, cfg.files.deny_globs)
    if not check.ok or check.target is None or check.rel is None:
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error=_path_access_error("put", resolved_path, check, kind="upload"),
        )
    target = check.target
    # Report where the file actually lands (#390 D5); identical to the
    # requested path unless an in-root symlink was followed.
    resolved_path = check.rel
    existing: Path | None = None
    # ``os.path.exists``: ``Path.exists`` raises ENAMETOOLONG on 3.12/3.13 and
    # took the bot down (#1578).
    if os.path.exists(target):
        if target.is_dir():
            return _FilePutResult(
                name=name,
                rel_path=None,
                size=None,
                error="upload target is a directory.",
            )
        if not force:
            existing = target
            target = deduplicate_target(target)
            # ``check.root`` is resolved and ``target`` is under it, so this
            # can't raise on a symlinked project path (it used to crash the
            # bot with ValueError, #390).
            resolved_path = target.relative_to(check.root)
            deny_rule = deny_reason(resolved_path, cfg.files.deny_globs)
            if deny_rule is not None:
                return _FilePutResult(
                    name=name,
                    rel_path=None,
                    size=None,
                    error=f"path denied by rule: `{deny_rule}`",
                )
            name = target.name
    # 255 bytes is NAME_MAX on Linux and macOS filesystems; refuse before the
    # download (the ``_N`` suffix above can push a name over it too).
    if any(len(os.fsencode(part)) > 255 for part in target.parts):
        return _FilePutResult(
            name=name, rel_path=None, size=None, error="file name is too long."
        )
    payload = await cfg.bot.download_file(file_path)
    if payload is None:
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error="couldn't download the file from Telegram, so it wasn't saved.",
        )
    if len(payload) > cfg.files.max_upload_bytes:
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error="file is too large to upload.",
        )
    if existing is not None:
        # #1031: a re-sent file that is byte-identical to the one already at
        # the requested name, or to one of its ``_N`` copies, is reused
        # rather than saved again. Names the deny globs cover are left out
        # before anything is read, so the returned path has passed them too.
        root = check.root
        collided = existing

        def _find_identical() -> Path | None:
            candidates = [
                candidate
                for candidate in upload_name_siblings(collided)
                if deny_reason(candidate.relative_to(root), cfg.files.deny_globs)
                is None
            ]
            return find_identical_file(candidates, payload)

        identical = await anyio.to_thread.run_sync(_find_identical)
        await anyio.lowlevel.checkpoint_if_cancelled()  # #1914
        # Not one that a dropped album has just taken back (``_discard_saved``).
        if identical is not None and os.path.exists(identical):
            reused_path = identical.relative_to(root)
            logger.info(
                "file_transfer.reused",
                name=identical.name,
                path=str(reused_path),
                size=len(payload),
            )
            result = _FilePutResult(
                name=identical.name,
                rel_path=reused_path,
                size=len(payload),
                error=None,
                reused=True,
            )
            if (owner := _OWNER.get(identical)) is not None:
                owner.reuses.append(result)
            return result
    # #1914: a /cancel or /new that came as the download ended.
    await anyio.lowlevel.checkpoint_if_cancelled()
    created = None if os.path.exists(target) else target
    try:
        write_bytes_atomic(target, payload)
    except OSError as exc:
        return _FilePutResult(
            name=name,
            rel_path=None,
            size=None,
            error=f"failed to write file: {exc}",
        )
    logger.info(
        "file_transfer.saved",
        name=name,
        path=str(resolved_path),
        size=len(payload),
    )
    result = _FilePutResult(
        name=name,
        rel_path=resolved_path,
        size=len(payload),
        error=None,
        created=created,
        stamp=_stamp(target),
    )
    _OWNER[target] = result
    return result


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns


def _discard_saved(saved: Sequence[_FilePutResult]) -> None:
    """#1914: a dropped album leaves no half behind. Not a file that it wrote
    over another, that changed since, or that another upload uses too."""
    for item in saved:
        if (
            item.created is not None
            and _OWNER.get(item.created) is item
            and all(any(use is own for own in saved) for use in item.reuses)
            and item.stamp == _stamp(item.created)
        ):
            with suppress(OSError):
                item.created.unlink()


async def _handle_file_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> None:
    reply = make_reply(cfg, msg)
    command, rest, error = parse_file_command(args_text)
    if error is not None:
        await reply(text=error)
        return
    if command == "put":
        await _handle_file_put(cfg, msg, rest, ambient_context, topic_store)
    else:
        await _handle_file_get(cfg, msg, rest, ambient_context, topic_store)


async def _handle_file_put_default(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> None:
    await _handle_file_put(cfg, msg, "", ambient_context, topic_store)


async def _save_file_put(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> _SavedFilePut | None:
    reply = make_reply(cfg, msg)
    document = msg.document
    if document is None:
        await reply(text=FILE_PUT_USAGE)
        return None
    plan = await _prepare_file_put_plan(
        cfg,
        msg,
        args_text,
        ambient_context,
        topic_store,
    )
    if plan is None:
        return None
    base_dir, rel_path, error = resolve_file_put_paths(
        plan,
        cfg=cfg,
        require_dir=False,
    )
    if error is not None:
        await reply(text=error)
        return None
    result = await _save_document_payload(
        cfg,
        document=document,
        run_root=plan.run_root,
        rel_path=rel_path,
        base_dir=base_dir,
        force=plan.force,
    )
    if result.error is not None:
        await reply(text=result.error)
        return None
    if result.rel_path is None or result.size is None:
        await reply(text="failed to save file.")
        return None
    return _SavedFilePut(
        context=plan.resolved.context,
        rel_path=result.rel_path,
        size=result.size,
        reused=result.reused,
    )


async def _handle_file_put(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> None:
    reply = make_reply(cfg, msg)
    saved = await _save_file_put(
        cfg,
        msg,
        args_text,
        ambient_context,
        topic_store,
    )
    if saved is None:
        return
    arrival_order.uploaded()
    context_label = _format_context(cfg.runtime, saved.context)
    if saved.reused:
        await reply(
            text=(
                f"already saved as `{saved.rel_path.as_posix()}` "
                f"in `{context_label}` (identical, {format_bytes(saved.size)})"
            ),
        )
        return
    await reply(
        text=(
            f"saved `{saved.rel_path.as_posix()}` "
            f"in `{context_label}` ({format_bytes(saved.size)})"
        ),
    )


async def _handle_file_put_group(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    messages: Sequence[TelegramIncomingMessage],
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> None:
    reply = make_reply(cfg, msg)
    saved_group = await _save_file_put_group(
        cfg,
        msg,
        args_text,
        messages,
        ambient_context,
        topic_store,
    )
    if saved_group is None:
        return
    arrival_order.uploaded()
    context_label = _format_context(cfg.runtime, saved_group.context)
    # #1031: files that were already there (identical) are reported apart
    # from the newly written ones and don't count towards the size.
    written = [item for item in saved_group.saved if not item.reused]
    reused = [item for item in saved_group.saved if item.reused]
    total_bytes = sum(item.size or 0 for item in written)
    dir_label: Path | None = saved_group.base_dir
    if dir_label is None and saved_group.saved:
        first_path = saved_group.saved[0].rel_path
        if first_path is not None:
            dir_label = first_path.parent
    if saved_group.saved:
        listed = written or reused
        saved_names = ", ".join(f"`{item.name}`" for item in listed)
        verb = "saved" if written else "already saved"
        detail = format_bytes(total_bytes) if written else "identical"
        if dir_label is not None:
            dir_text = dir_label.as_posix()
            if not dir_text.endswith("/"):
                dir_text = f"{dir_text}/"
            text = (
                f"{verb} {saved_names} to `{dir_text}` in `{context_label}` ({detail})"
            )
        else:
            text = f"{verb} {saved_names} in `{context_label}` ({detail})"
        if written and reused:
            reused_names = ", ".join(f"`{item.name}`" for item in reused)
            text = f"{text}\n\nalready saved: {reused_names} (identical)"
    else:
        text = "failed to upload files."
    failure_text = _format_file_put_failures(saved_group.failed)
    if failure_text is not None:
        text = f"{text}\n\n{failure_text}"
    await reply(text=text)


async def _save_file_put_group(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    messages: Sequence[TelegramIncomingMessage],
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> _SavedFilePutGroup | None:
    reply = make_reply(cfg, msg)
    documents = [item.document for item in messages if item.document is not None]
    if not documents:
        await reply(text=FILE_PUT_USAGE)
        return None
    plan = await _prepare_file_put_plan(
        cfg,
        msg,
        args_text,
        ambient_context,
        topic_store,
    )
    if plan is None:
        return None
    base_dir, _, error = resolve_file_put_paths(
        plan,
        cfg=cfg,
        require_dir=True,
    )
    if error is not None:
        await reply(text=error)
        return None
    saved: list[_FilePutResult] = []
    failed: list[_FilePutResult] = []
    try:
        for document in documents:
            result = await _save_document_payload(
                cfg,
                document=document,
                run_root=plan.run_root,
                rel_path=None,
                base_dir=base_dir,
                force=plan.force,
            )
            if result.error is None:
                saved.append(result)
            else:
                failed.append(result)
    except anyio.get_cancelled_exc_class():
        _discard_saved(saved)
        raise
    return _SavedFilePutGroup(
        context=plan.resolved.context,
        base_dir=base_dir,
        saved=saved,
        failed=failed,
    )


async def _handle_file_get(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    ambient_context: RunContext | None,
    topic_store: TopicStateStore | None,
) -> None:
    reply = make_reply(cfg, msg)
    if not await _check_file_permissions(cfg, msg):
        return
    try:
        resolved = cfg.runtime.resolve_message(
            text=args_text,
            reply_text=msg.routing_reply_text,
            ambient_context=ambient_context,
            chat_id=msg.chat_id,
        )
    except DirectiveError as exc:
        await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
        return
    topic_key = _topic_key(msg, cfg) if topic_store is not None else None
    await _maybe_update_topic_context(
        cfg=cfg,
        msg=msg,
        topic_store=topic_store,
        topic_key=topic_key,
        context=resolved.context,
        context_source=resolved.context_source,
    )
    if resolved.context is None or resolved.context.project is None:
        await reply(text="no project context available for file download.")
        return
    try:
        # #1298: off the event loop (a branch context may add a worktree).
        run_root = await anyio.to_thread.run_sync(
            cfg.runtime.resolve_run_cwd, resolved.context
        )
    except ConfigError as exc:
        await reply(text=error_reply(exc, RUN_CWD_NEXT_STEP, keep_paths=True))
        return
    if run_root is None:
        await reply(text="no project context available for file download.")
        return
    path_value = resolved.prompt
    if not path_value.strip():
        await reply(text=FILE_GET_USAGE)
        return
    rel_path = normalize_relative_path(path_value)
    if rel_path is None:
        await reply(text="invalid download path.")
        return
    # #390: deny on the requested and the symlink-resolved path, before any
    # existence check (no oracle), so ``cfg.txt -> .env`` can't leak ``.env``.
    check = check_path_access(run_root, rel_path, cfg.files.deny_globs)
    if not check.ok or check.target is None or check.rel is None:
        await reply(text=_path_access_error("get", rel_path, check, kind="download"))
        return
    target = check.target
    if not os.path.exists(target):  # never raises, unlike Path.exists (#1578)
        await reply(text="file does not exist.")
        return
    if target.is_dir():
        try:
            # Walk and deny-check the real path; keep the requested names
            # in the archive (#390 D5b). Off the event loop: walking and
            # deflating up to the cap stalls every chat otherwise (#1298).
            payload = await anyio.to_thread.run_sync(
                partial(
                    zip_directory,
                    check.root,
                    check.rel,
                    cfg.files.deny_globs,
                    max_bytes=cfg.files.max_download_bytes,
                    arc_prefix=rel_path,
                )
            )
        except ZipTooLargeError:
            await reply(text="file is too large to send.")
            return
        except OSError as exc:
            await reply(text=f"failed to read directory: {exc}")
            return
        filename = f"{rel_path.name or 'archive'}.zip"
    else:
        # #211: read up to (max + 1) bytes in a single open() — no TOCTOU
        # window between size check and read. If the file grew past the cap
        # mid-read we'd still detect it via len(payload) here. The blocking
        # read is offloaded to a worker thread to keep the event loop free.
        max_bytes = cfg.files.max_download_bytes

        def _read_capped() -> bytes:
            with open(target, "rb") as f:
                return f.read(max_bytes + 1)

        try:
            payload = await anyio.to_thread.run_sync(_read_capped)
        except OSError as exc:
            await reply(text=f"failed to read file: {exc}")
            return
        if len(payload) > max_bytes:
            await reply(text="file is too large to send.")
            return
        # The requested name, not the link destination's (#390 D5b).
        filename = rel_path.name
    if len(payload) > cfg.files.max_download_bytes:
        await reply(text="file is too large to send.")
        return
    sent = await cfg.bot.send_document(
        chat_id=msg.chat_id,
        filename=neutralise_controls(filename),  # #1593: no bidi disguise
        content=payload,
        reply_to_message_id=msg.message_id,
        message_thread_id=msg.thread_id,
    )
    if sent is None:
        # #1969: say why, when Telegram (or the network) gave a reason.
        pop = getattr(cfg.bot, "pop_document_error", None)
        reason = pop(msg.chat_id) if callable(pop) else None
        await reply(
            text=f"failed to send file: {neutralise_controls(reason)}"
            if reason
            else "failed to send file."
        )
        return
    logger.info(
        "file_transfer.sent",
        chat_id=msg.chat_id,
        filename=filename,
        size=len(payload),
    )
