from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import cast

import anyio

from ... import arrival_mode
from ...antigravity import config_hold
from ...commands import CommandExecutor, RunMode, RunRequest, RunResult
from ...config import ConfigError
from ...context import RunContext
from ...logging import bind_run_context, clear_context, get_logger
from ...model import Action, ActionEvent, EngineId, ResumeToken, UntetherEvent
from ...progress import ProgressTracker
from ...router import RunnerUnavailableError
from ...runner import RETIRED_CARDS_KEY, Runner
from ...runner_bridge import (
    ExecBridgeConfig,
    RunningTasks,
    _retire_review_cards,
    handle_message,
)
from ...runner_bridge import (
    IncomingMessage as RunnerIncomingMessage,
)
from ...runners.run_options import EngineRunOptions, apply_run_options
from ...scheduler import ThreadScheduler
from ...transport import (
    MessageRef,
    RenderedMessage,
    SendOptions,
    Transport,
)
from ...transport_runtime import TransportRuntime
from ...utils import antigravity_plan
from ...utils.error_display import (
    ENGINE_UNAVAILABLE_NEXT_STEP,
    RUN_CWD_NEXT_STEP,
    error_reply,
)
from ...utils.paths import (
    reset_run_base_dir,
    reset_run_channel_id,
    reset_run_context,
    reset_run_sender_id,
    reset_run_thread_id,
    reset_run_trigger_source,
    set_run_base_dir,
    set_run_channel_id,
    set_run_context,
    set_run_sender_id,
    set_run_thread_id,
    set_run_trigger_source,
)
from .. import arrival_order, settings_barrier
from ..approval_originator import message_sender
from ..bridge import send_plain
from ..engine_overrides import (
    allowed_reasoning_levels,
    codex_reasoning_levels,
    drop_unsupported_reasoning,
    supports_reasoning,
)
from ..outbox_delivery import outbox_run_scope

logger = get_logger(__name__)


@dataclass(slots=True)
class _ResumeLineProxy:
    runner: Runner

    @property
    def engine(self) -> str:
        return self.runner.engine

    def is_resume_line(self, line: str) -> bool:
        return self.runner.is_resume_line(line)

    def format_resume(self, _: ResumeToken) -> str:
        return ""

    def extract_resume(self, text: str | None) -> ResumeToken | None:
        return self.runner.extract_resume(text)

    def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        return self.runner.run(prompt, resume)


@dataclass(slots=True)
class _PreludeRunner:
    runner: Runner
    prelude_events: Sequence[UntetherEvent]

    @property
    def engine(self) -> str:
        return self.runner.engine

    def is_resume_line(self, line: str) -> bool:
        return self.runner.is_resume_line(line)

    def format_resume(self, token: ResumeToken) -> str:
        return self.runner.format_resume(token)

    def extract_resume(self, text: str | None) -> ResumeToken | None:
        return self.runner.extract_resume(text)

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        for event in self.prelude_events:
            yield event
        # ``aclosing`` so closing this wrapper also closes the runner's
        # generator in the same task (see ``BaseRunner.run_with_resume_lock``).
        async with contextlib.aclosing(self.runner.run(prompt, resume)) as events:
            async for event in events:
                yield event


def _reasoning_note(engine: str, message: str) -> ActionEvent:
    return ActionEvent(
        engine=engine,
        action=Action(
            id=f"{engine}.override.reasoning",
            kind="note",
            title=message,
            detail={},
        ),
        phase="completed",
        ok=True,
    )


def _resolve_reasoning_override(
    *, engine: str, run_options: EngineRunOptions | None
) -> tuple[EngineRunOptions | None, ActionEvent | None]:
    """Sanitise the run's reasoning level and build the note to show, if any.

    ``_resolve_engine_run_options`` already drops a retired level (#416);
    re-applying the pure helper here covers callers that pass raw options and
    is a no-op for resolver output. The INFO log lives here, not in the
    helper, so it fires once per run and never per option comparison.
    """
    run_options = drop_unsupported_reasoning(engine, run_options)
    if run_options is None:
        return None, None
    if run_options.ignored_reasoning:
        level = run_options.ignored_reasoning
        logger.info(
            "run.reasoning.unsupported_level_ignored",
            engine=engine,
            # Not ``level=``: structlog's add_log_level overwrites that key.
            reasoning_level=level,
            # #1412: the list the level was checked against (Codex: the
            # model's own levels), not the engine-wide vocabulary.
            allowed=list(
                codex_reasoning_levels(run_options.model)
                if engine == "codex"
                else allowed_reasoning_levels(engine)
            ),
        )
        if level in allowed_reasoning_levels(engine):
            # #846: a real level this model doesn't list (Codex catalogue).
            message = (
                f"reasoning level `{level}` isn't available for this model;"
                " using the engine default. Pick a level in /config"
                " \N{RIGHTWARDS ARROW} Reasoning."
            )
        else:
            message = (
                f"reasoning level `{level}` isn't supported for `{engine}` any"
                " more; using the engine default. Pick a level in /config"
                " \N{RIGHTWARDS ARROW} Reasoning."
            )
        return run_options, _reasoning_note(engine, message)
    if run_options.reasoning and not supports_reasoning(engine):
        message = f"reasoning override is not supported for `{engine}`; ignoring."
        return run_options, _reasoning_note(engine, message)
    return run_options, None


def _should_show_resume_line(
    *,
    show_resume_line: bool,
    stateful_mode: bool,
    context: RunContext | None,
) -> bool:
    if show_resume_line:
        return True
    return not stateful_mode


async def _send_runner_unavailable(
    exec_cfg: ExecBridgeConfig,
    *,
    chat_id: int,
    user_msg_id: int,
    resume_token: ResumeToken | None,
    runner: Runner,
    reason: str,
    thread_id: int | None = None,
) -> None:
    tracker = ProgressTracker(engine=runner.engine)
    tracker.set_resume(resume_token)
    state = tracker.snapshot(resume_formatter=runner.format_resume)
    message = exec_cfg.presenter.render_final(
        state,
        elapsed_s=0.0,
        status="error",
        answer=error_reply(reason, ENGINE_UNAVAILABLE_NEXT_STEP),
    )
    if arrival_order.answer_settled():
        return  # cancelled before, and its card says so
    reply_to = MessageRef(channel_id=chat_id, message_id=user_msg_id)
    await exec_cfg.transport.send(
        channel_id=chat_id,
        message=message,
        options=SendOptions(reply_to=reply_to, notify=True, thread_id=thread_id),
    )


async def _carry_out_later(
    rerun: Callable[[], Awaitable[None]],
    plan_id: str,
    transport: Transport,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
) -> None:
    """**Run anyway** on an approved plan: its approval ends with this run. The tap
    is a new decision, so the chat's mode counts again, also for a plan that a
    person approved: not carried out if that is stricter than the run's by now."""
    plan = antigravity_plan.peek(plan_id, chat_id)
    if plan is not None and antigravity_plan.approval_stands(plan_id):
        own = antigravity_plan.approve_mode(plan.engine)
        settled = await settings_barrier.mode_settled(chat_id)
        if not settled or arrival_mode.stricter_than_plan(
            chat_id, thread_id, plan.engine, own
        ):
            from .antigravity_plan import refuse_outdated

            await refuse_outdated(
                transport,
                plan_id,
                chat_id=chat_id,
                reply_to=user_msg_id,
                thread_id=thread_id,
                stricter=True,
            )
            return
    unused: list[str] = []
    try:
        await rerun()
    finally:
        unused = antigravity_plan.run_over(plan_id)
    retired = antigravity_plan.retire(unused, "closed")
    await _retire_review_cards(transport, {RETIRED_CARDS_KEY: retired})


async def _run_engine(
    *,
    exec_cfg: ExecBridgeConfig,
    runtime: TransportRuntime,
    running_tasks: RunningTasks | None,
    chat_id: int,
    user_msg_id: int,
    text: str,
    resume_token: ResumeToken | None,
    context: RunContext | None,
    reply_ref: MessageRef | None = None,
    on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]]
    | None = None,
    on_resume_failed: Callable[[ResumeToken], Awaitable[bool | None]] | None = None,
    engine_override: EngineId | None = None,
    thread_id: int | None = None,
    show_resume_line: bool = True,
    progress_ref: MessageRef | None = None,
    run_options: EngineRunOptions | None = None,
    budget_bypass: bool = False,
    may_start: Callable[[], Awaitable[bool]] | None = None,
    on_spawn: Callable[[bool], None] | None = None,
    chat: tuple[Transport, RunningTasks | None] | None = None,
) -> None:
    """``chat``: the real chat's transport and runs, for a captured run (its
    own reach nobody).
    ``may_start`` (#1717) and ``on_spawn`` (#1568): see ``handle_message``.
    Not passed on to a budget refusal's Run anyway: that tap is a new
    decision."""
    reply = partial(
        send_plain,
        exec_cfg.transport,
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        thread_id=thread_id,
    )

    # Reject new runs while draining for restart
    from ...shutdown import is_shutting_down

    if is_shutting_down():
        if arrival_order.answer_settled():
            return
        text = "Untether is restarting — try again shortly."
        # #1935: on its queued card, if it has one: nothing else ever ends that.
        if progress_ref is None or not await exec_cfg.transport.edit(
            ref=progress_ref, message=RenderedMessage(text=text)
        ):
            await reply(text=text)
        return

    # #896: "Stop at limit" — refuse new runs once today's spend reached the
    # daily budget. Every run start (prompts, /continue, crons, webhooks,
    # /at, loop fires, command runs) passes here.
    if not budget_bypass:
        from ...budget_gate import daily_gate

        blocked = daily_gate(run_options)
        if blocked is not None:
            if arrival_order.answer_settled():
                return  # its card says so
            from ..budget_notice import refuse_run

            rerun = partial(
                _run_engine,
                exec_cfg=exec_cfg,
                runtime=runtime,
                running_tasks=running_tasks,
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                text=text,
                resume_token=resume_token,
                context=context,
                reply_ref=reply_ref,
                on_thread_known=on_thread_known,
                on_resume_failed=on_resume_failed,
                engine_override=engine_override,
                thread_id=thread_id,
                show_resume_line=show_resume_line,
                progress_ref=None,
                run_options=run_options,
                budget_bypass=True,
            )
            if context is not None and context.approved_plan:
                antigravity_plan.keep_for_retry(context.approved_plan)
                rerun = partial(
                    _carry_out_later,
                    rerun,
                    context.approved_plan,
                    exec_cfg.transport,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    thread_id=thread_id,
                )
            await refuse_run(
                exec_cfg.transport,
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                thread_id=thread_id,
                context=context,
                progress_ref=progress_ref,
                daily=blocked[0],
                limit=blocked[1],
                rerun=rerun,
            )
            return

    logger.debug(
        "handle.engine_start",
        chat_id=chat_id,
        engine=str(engine_override) if engine_override else None,
        resume=resume_token.value if resume_token else None,
    )
    try:
        try:
            entry = runtime.resolve_runner(
                resume_token=resume_token,
                engine_override=engine_override,
            )
        except RunnerUnavailableError as exc:
            await reply(text=error_reply(exc, ENGINE_UNAVAILABLE_NEXT_STEP))
            return
        runner: Runner = entry.runner
        effective_resume = show_resume_line
        if run_options is not None and run_options.show_resume_line is not None:
            effective_resume = run_options.show_resume_line
        if not effective_resume:
            runner = cast(Runner, _ResumeLineProxy(runner))
        # #416: reassign before apply_run_options so build_args, the footer,
        # runner_bridge and spawn_run_options all see the sanitised level.
        run_options, warning = _resolve_reasoning_override(
            engine=runner.engine, run_options=run_options
        )
        if warning is not None:
            runner = cast(Runner, _PreludeRunner(runner, [warning]))
        if not entry.available:
            reason = entry.issue or "engine unavailable"
            await _send_runner_unavailable(
                exec_cfg,
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                resume_token=resume_token,
                runner=runner,
                reason=reason,
                thread_id=thread_id,
            )
            return
        try:
            # #1298: off the event loop - a branch context may add a
            # worktree, which would stall every chat.
            cwd = await anyio.to_thread.run_sync(runtime.resolve_run_cwd, context)
        except ConfigError as exc:
            await reply(text=error_reply(exc, RUN_CWD_NEXT_STEP, keep_paths=True))
            return
        logger.info(
            "handle.engine_resolved",
            engine=runner.engine,
            resume=resume_token.value if resume_token else None,
            cwd=str(cwd) if cwd is not None else None,
        )
        if runner.engine == "antigravity":
            from ..held_jobs import announce_before_run

            chat_transport, chat_tasks = chat or (exec_cfg.transport, running_tasks)
            await announce_before_run(
                chat_transport,
                cwd,
                chat_id=chat_id,
                thread_id=thread_id,
                running_tasks=chat_tasks,
            )
        run_base_token = set_run_base_dir(cwd)
        run_channel_token = set_run_channel_id(chat_id)
        # #826: loop registrations record the run's topic.
        run_thread_token = set_run_thread_id(thread_id)
        # #388: the user whose message started the run (None for cron,
        # webhook, /at and loop fires) — pending approvals record it.
        run_sender_token = set_run_sender_id(message_sender(chat_id, user_msg_id))
        # #1044: what started the run (None = a person's message), so a
        # runner can tell an /at or loop re-fire from someone in the chat.
        run_trigger_token = set_run_trigger_source(
            context.trigger_source if context is not None else None
        )
        # #981: where a decision taken later (a plan card) has to run.
        run_context_token = set_run_context(context)
        launching_token = arrival_mode.RUNNER.set(entry.runner)
        run_hold_token = config_hold.run_started()
        session_free: list[anyio.Event] = []
        try:
            run_fields = {
                "chat_id": chat_id,
                "user_msg_id": user_msg_id,
                "engine": runner.engine,
                "resume": resume_token.value if resume_token else None,
            }
            if context is not None:
                run_fields["project"] = context.project
                run_fields["branch"] = context.branch
                # #1120: so runner.completed can be tied to its trigger fire.
                if context.trigger_source is not None:
                    run_fields["trigger"] = context.trigger_source
                if context.run_id is not None:
                    run_fields["run_id"] = context.run_id
            if cwd is not None:
                run_fields["cwd"] = str(cwd)
            bind_run_context(**run_fields)
            context_line = runtime.format_context_line(context)
            incoming = RunnerIncomingMessage(
                channel_id=chat_id,
                message_id=user_msg_id,
                text=text,
                reply_to=reply_ref,
                thread_id=thread_id,
            )
            # #924: one outbox cutoff per dispatch (wall clock, before the
            # engine spawns), registered against the run's cwd so a
            # concurrent same-project run can't quarantine this run's files.
            outbox_since = time.time()

            async def thread_known(token: ResumeToken, free: anyio.Event) -> None:
                session_free.append(free)
                if on_thread_known is not None:
                    await on_thread_known(token, free)

            with (
                apply_run_options(run_options),
                outbox_run_scope(cwd, outbox_since),
            ):
                await handle_message(
                    exec_cfg,
                    runner=runner,
                    incoming=incoming,
                    resume_token=resume_token,
                    context=context,
                    context_line=context_line,
                    strip_resume_line=runtime.is_resume_line,
                    running_tasks=running_tasks,
                    on_thread_known=thread_known if on_thread_known else None,
                    on_resume_failed=on_resume_failed,
                    progress_ref=progress_ref,
                    outbox_since=outbox_since,
                    may_start=may_start,
                    on_spawn=on_spawn,
                )
        finally:
            for free in session_free:
                free.set()  # #1980: however the run ended, or the next one waits
            reset_run_base_dir(run_base_token)
            reset_run_channel_id(run_channel_token)
            reset_run_thread_id(run_thread_token)
            reset_run_sender_id(run_sender_token)
            reset_run_trigger_source(run_trigger_token)
            reset_run_context(run_context_token)
            arrival_mode.RUNNER.reset(launching_token)
            config_hold.run_ended(run_hold_token)
    except Exception as exc:
        logger.exception(
            "handle.worker_failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
    finally:
        clear_context()


class _CaptureTransport:
    private = True  # nothing sent here reaches the chat

    def __init__(self) -> None:
        self._next_id = 1
        self.last_message: RenderedMessage | None = None

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef:
        thread_id = options.thread_id if options is not None else None
        ref = MessageRef(channel_id=channel_id, message_id=self._next_id)
        self._next_id += 1
        self.last_message = message
        return MessageRef(
            channel_id=ref.channel_id,
            message_id=ref.message_id,
            thread_id=thread_id,
        )

    async def edit(
        self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
    ) -> MessageRef:
        self.last_message = message
        return ref

    async def delete(self, *, ref: MessageRef) -> bool:
        return True

    async def close(self) -> None:
        return None


class _TelegramCommandExecutor(CommandExecutor):
    def __init__(
        self,
        *,
        exec_cfg: ExecBridgeConfig,
        runtime: TransportRuntime,
        running_tasks: RunningTasks,
        scheduler: ThreadScheduler,
        on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None,
        engine_overrides_resolver: Callable[
            [EngineId], Awaitable[EngineRunOptions | None]
        ]
        | None,
        chat_id: int,
        user_msg_id: int,
        thread_id: int | None,
        show_resume_line: bool,
        stateful_mode: bool,
        default_engine_override: EngineId | None,
    ) -> None:
        self._exec_cfg = exec_cfg
        self._runtime = runtime
        self._running_tasks = running_tasks
        self._scheduler = scheduler
        self._on_thread_known = on_thread_known
        self._engine_overrides_resolver = engine_overrides_resolver
        self._chat_id = chat_id
        self._user_msg_id = user_msg_id
        self._thread_id = thread_id
        self._show_resume_line = show_resume_line
        self._stateful_mode = stateful_mode
        self._default_engine_override = default_engine_override
        self._reply_ref = MessageRef(
            channel_id=chat_id,
            message_id=user_msg_id,
            thread_id=thread_id,
        )

    def _apply_default_context(self, request: RunRequest) -> RunRequest:
        if request.context is not None:
            return request
        context = self._runtime.default_context_for_chat(self._chat_id)
        if context is None:
            return request
        return RunRequest(
            prompt=request.prompt,
            engine=request.engine,
            context=context,
        )

    def _apply_default_engine(self, request: RunRequest) -> RunRequest:
        if request.engine is not None or self._default_engine_override is None:
            return request
        return RunRequest(
            prompt=request.prompt,
            engine=self._default_engine_override,
            context=request.context,
        )

    async def send(
        self,
        message: RenderedMessage | str,
        *,
        reply_to: MessageRef | None = None,
        notify: bool = True,
    ) -> MessageRef | None:
        rendered = (
            message
            if isinstance(message, RenderedMessage)
            else RenderedMessage(text=message)
        )
        reply_ref = self._reply_ref if reply_to is None else reply_to
        settings_barrier.written()
        return await self._exec_cfg.transport.send(
            channel_id=self._chat_id,
            message=rendered,
            options=SendOptions(
                reply_to=reply_ref,
                notify=notify,
                thread_id=self._thread_id,
            ),
        )

    async def edit(
        self,
        ref: MessageRef,
        message: RenderedMessage | str,
    ) -> MessageRef | None:
        rendered = (
            message
            if isinstance(message, RenderedMessage)
            else RenderedMessage(text=message)
        )
        settings_barrier.written()
        return await self._exec_cfg.transport.edit(ref=ref, message=rendered)

    async def enqueue_resume(
        self,
        prompt: str,
        resume: ResumeToken,
        *,
        context: RunContext | None,
        reply_to_message_id: int,
        thread_id: int | None = None,
    ) -> None:
        """#981: resume *resume* in this chat as a queued follow-up — the
        same scheduler path a reply takes, so it waits for (and holds) the
        session like any other message. Not part of the ``CommandExecutor``
        protocol: built-in callback backends look it up with ``getattr``."""
        dropped = arrival_order.answer_superseded()  # #1922
        await self._scheduler.enqueue_resume(
            self._chat_id,
            reply_to_message_id,
            prompt,
            resume,
            context=context,
            thread_id=thread_id if thread_id is not None else self._thread_id,
            superseded=dropped,
            answers=self._reply_ref if dropped is not None else None,
        )

    async def run_one(
        self, request: RunRequest, *, mode: RunMode = "emit"
    ) -> RunResult:
        request = self._apply_default_context(request)
        request = self._apply_default_engine(request)
        effective_show_resume_line = _should_show_resume_line(
            show_resume_line=self._show_resume_line,
            stateful_mode=self._stateful_mode,
            context=request.context,
        )
        engine = self._runtime.resolve_engine(
            engine_override=request.engine,
            context=request.context,
        )
        run_options = None
        if self._engine_overrides_resolver is not None:
            run_options = await self._engine_overrides_resolver(engine)
        on_thread_known = (
            self._scheduler.note_thread_known
            if self._on_thread_known is None
            else self._on_thread_known
        )
        if mode == "capture":
            from ...budget_gate import daily_block_text, daily_gate

            blocked = daily_gate(run_options)
            if blocked is not None:
                # #896: a captured run has nobody to show a notice or a Run
                # anyway button to (its transport is private) — hand the
                # refusal back to the plugin instead.
                logger.warning(
                    "cost_budget.run_blocked",
                    scope="per_day",
                    chat_id=self._chat_id,
                    thread_id=self._thread_id,
                    trigger=(
                        request.context.trigger_source if request.context else None
                    ),
                    mode="capture",
                    daily_cost=round(blocked[0], 4),
                    budget=blocked[1],
                )
                return RunResult(
                    engine=engine,
                    message=RenderedMessage(
                        text=daily_block_text(*blocked, skipped=None)
                    ),
                    refused="daily_budget",
                )
            capture = _CaptureTransport()
            exec_cfg = ExecBridgeConfig(
                transport=capture,
                presenter=self._exec_cfg.presenter,
                final_notify=False,
            )
            await _run_engine(
                exec_cfg=exec_cfg,
                runtime=self._runtime,
                running_tasks={},
                chat_id=self._chat_id,
                user_msg_id=self._user_msg_id,
                text=request.prompt,
                resume_token=None,
                context=request.context,
                reply_ref=self._reply_ref,
                on_thread_known=on_thread_known,
                engine_override=engine,
                thread_id=self._thread_id,
                show_resume_line=effective_show_resume_line,
                run_options=run_options,
                chat=(self._exec_cfg.transport, self._running_tasks),
            )
            return RunResult(engine=engine, message=capture.last_message)
        await _run_engine(
            exec_cfg=self._exec_cfg,
            runtime=self._runtime,
            running_tasks=self._running_tasks,
            chat_id=self._chat_id,
            user_msg_id=self._user_msg_id,
            text=request.prompt,
            resume_token=None,
            context=request.context,
            reply_ref=self._reply_ref,
            on_thread_known=on_thread_known,
            engine_override=engine,
            thread_id=self._thread_id,
            show_resume_line=effective_show_resume_line,
            run_options=run_options,
        )
        return RunResult(engine=engine, message=None)

    async def run_many(
        self,
        requests: Sequence[RunRequest],
        *,
        mode: RunMode = "emit",
        parallel: bool = False,
    ) -> list[RunResult]:
        if not parallel:
            return [await self.run_one(request, mode=mode) for request in requests]
        results: list[RunResult | None] = [None] * len(requests)

        async with anyio.create_task_group() as tg:

            async def run_idx(idx: int, request: RunRequest) -> None:
                results[idx] = await self.run_one(request, mode=mode)

            for idx, request in enumerate(requests):
                tg.start_soon(run_idx, idx, request)

        return [result for result in results if result is not None]
