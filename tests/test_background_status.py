"""#777: live background-task status — rendering, throttle, status lifecycle.

Renders over the native task map (``ClaudeTask`` from #776); tasks here are
real ``ClaudeTask`` objects so the duck-typed fields can't drift from the
runner's.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from tests.telegram_fakes import FakeTransport
from untether.background_status import (
    BackgroundStatusManager,
    BackgroundStatusPanel,
    chat_live_background_count,
    drop_still_running_claims,
    escape_markdown,
    format_bg_elapsed,
    format_done_row,
    format_live_row,
    format_tokens,
    register_live_count_source,
    render_background_block,
    unregister_live_count_source,
)
from untether.commands import CommandContext
from untether.markdown import MarkdownFormatter, MarkdownParts
from untether.progress import ProgressState, ProgressTracker
from untether.runner_bridge import ProgressEdits
from untether.runners.claude import ClaudeTask
from untether.settings import ProgressSettings
from untether.telegram.commands.ping import BACKEND as PING
from untether.telegram.render import prepare_telegram
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio


def _agent(
    tid: str = "a1",
    desc: str = "verifier",
    *,
    started: float = 0.0,
    tokens: int | None = 52_470,
    tools: int | None = 7,
    step: str | None = "Running tests",
    status: str = "running",
    ended: float | None = None,
) -> ClaudeTask:
    usage: dict[str, Any] | None = None
    if tokens is not None or tools is not None:
        usage = {}
        if tokens is not None:
            usage["total_tokens"] = tokens
        if tools is not None:
            usage["tool_uses"] = tools
    return ClaudeTask(
        task_id=tid,
        task_type="local_agent",
        description=desc,
        is_backgrounded=True,
        status=status,
        started_at=started,
        ended_at=ended,
        last_usage=usage,
        last_step=step,
    )


def _bash(
    tid: str = "b1",
    desc: str = "gh run watch",
    *,
    started: float = 0.0,
    status: str = "running",
    ended: float | None = None,
) -> ClaudeTask:
    return ClaudeTask(
        task_id=tid,
        task_type="local_bash",
        description=desc,
        is_backgrounded=True,
        status=status,
        started_at=started,
        ended_at=ended,
    )


# ── formatting ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (950, "950"),
        (1_000, "1k"),
        (9_500, "9.5k"),
        (38_104, "38k"),
        (52_470, "52k"),
        (999_999, "1M"),
        (1_234_567, "1.2M"),
        (12_600_000, "13M"),
    ],
)
def test_format_tokens(value: int, expected: str) -> None:
    assert format_tokens(value) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0s"), (45, "45s"), (65, "1m05s"), (192, "3m12s"), (3900, "1h05m")],
)
def test_format_bg_elapsed(seconds: float, expected: str) -> None:
    assert format_bg_elapsed(seconds) == expected


def test_agent_row_has_elapsed_tokens_tools_and_step() -> None:
    row = format_live_row(_agent(started=100.0), now=292.0)
    assert row == "🤖 verifier · 3m12s · 52k tok · 7 tools · Running tests"


def test_agent_row_before_first_progress_event() -> None:
    row = format_live_row(_agent(tokens=None, tools=None, step=None), now=5.0)
    assert row == "🤖 verifier · 5s"


def test_single_tool_is_singular() -> None:
    assert "1 tool ·" in format_live_row(_agent(tools=1), now=1.0)


def test_bash_row_is_description_and_elapsed() -> None:
    assert format_live_row(_bash(started=0.0), now=65.0) == "🐚 gh run watch · 1m05s"


def test_long_description_and_step_are_shortened_to_one_line() -> None:
    task = _agent(desc="line one\nline two " + "x" * 200, step="Running " + "y" * 200)
    row = format_live_row(task, now=1.0)
    assert "\n" not in row
    label, *_rest, step = row.split(" · ")
    assert len(label) <= 2 + 60 and label.endswith("…")
    assert len(step) <= 40


@pytest.mark.parametrize(
    ("status", "mark", "word"),
    [
        ("completed", "✅", "done"),
        ("ended", "✅", "done"),
        ("failed", "❌", "failed"),
        ("killed", "⏹️", "stopped"),
        ("stopped", "⏹️", "stopped"),
        ("running", "⏹️", "stopped"),  # the process went away first
    ],
)
def test_done_row_marks(status: str, mark: str, word: str) -> None:
    task = _agent(status=status, started=0.0, ended=260.0, tokens=61_000)
    label = "verifier" if word == "done" else f"verifier {word}"
    assert format_done_row(task, now=999.0) == f"{mark} {label} · 4m20s · 61k tok"


def test_done_row_never_says_done_twice() -> None:
    task = _agent(desc="Run python sleep 40 agent done", status="completed", ended=50.0)
    row = format_done_row(task, now=99.0)
    assert row == "✅ Run python sleep 40 agent done · 50s · 52k tok"


def test_block_lists_only_live_top_level_background_tasks() -> None:
    nested = ClaudeTask(
        task_id="n1",
        task_type="local_bash",
        description="subagent's own tool",
        is_backgrounded=False,
        owned_by_subagent=True,
    )
    fg = ClaudeTask(task_id="f1", task_type="local_bash", is_backgrounded=False)
    done = _bash("b0", "old", status="completed", ended=1.0)
    block = render_background_block(
        [_agent(started=0.0), _bash(started=1.0), nested, fg, done], now=60.0
    )
    assert block is not None
    lines = block.split("  \n")
    assert lines[0] == "⏳ background (2)"
    assert lines[1].startswith("🤖 verifier · 1m00s")
    assert lines[2] == "🐚 gh run watch · 59s"
    assert len(lines) == 3


def test_1774_block_masks_a_key_in_a_shell_command() -> None:
    key = "sk-ant-api03-" + "A" * 40
    block = render_background_block([_bash("b1", f"X_KEY={key} gh run")], now=1.0)
    assert block is not None
    assert "AAAA" not in block
    assert "secret" in block


def test_block_is_none_without_live_background_work() -> None:
    assert render_background_block([], now=0.0) is None
    assert (
        render_background_block([_bash(status="completed", ended=1.0)], now=2.0) is None
    )


def test_block_row_cap_adds_more_line() -> None:
    tasks = [_bash(f"b{i}", f"job {i}", started=float(i)) for i in range(8)]
    block = render_background_block(tasks, now=100.0, max_rows=3)
    assert block is not None
    lines = block.split("  \n")
    assert lines[0] == "⏳ background (8)"
    assert [ln.split(" · ")[0] for ln in lines[1:4]] == [
        "🐚 job 0",
        "🐚 job 1",
        "🐚 job 2",
    ]
    assert lines[4] == "+5 more"


def test_block_escapes_markdown_in_descriptions() -> None:
    task = _bash(desc="**bold** [x](http://evil.example) <b>hi</b> `code`")
    block = render_background_block([task], now=1.0)
    assert block is not None
    text, entities = prepare_telegram(MarkdownParts(header="working", body=block))
    assert "**bold** [x](http://evil.example) <b>hi</b> `code`" in text
    assert not [e for e in entities if e["type"] in {"bold", "code", "italic"}]
    # A bare URL may still be linkified, but only as itself — the escaped
    # ``[x](…)`` can't hide a link behind other text.
    for e in entities:
        if e["type"] == "text_link":
            shown = text.encode("utf-16-le")[
                e["offset"] * 2 : (e["offset"] + e["length"]) * 2
            ].decode("utf-16-le")
            assert shown == e["url"]


def test_escape_markdown_is_reversible_by_the_renderer() -> None:
    raw = r"a\b*c_d[e]f(g)h~i|j<k>l#m!n&o`p"
    text, _ = prepare_telegram(MarkdownParts(header=escape_markdown(raw)))
    assert text == raw


def test_formatter_appends_block_below_actions() -> None:
    state = ProgressState(
        engine="claude",
        action_count=0,
        actions=(),
        resume=None,
        resume_line=None,
        context_line=None,
        background="⏳ background (1)",
    )
    parts = MarkdownFormatter().render_progress_parts(state, elapsed_s=1.0)
    assert parts.body == "⏳ background (1)"


def test_progress_settings_defaults_and_bounds() -> None:
    settings = ProgressSettings()
    assert settings.show_background_tasks is True
    assert settings.background_tasks_max_rows == 5
    with pytest.raises(ValueError, match="background_tasks_max_rows"):
        ProgressSettings(background_tasks_max_rows=0)


# ── pre-result block through ProgressEdits ─────────────────────────────────


@dataclass
class _Presenter:
    rendered: list[ProgressState] = field(default_factory=list)

    def render_progress(self, state, *, elapsed_s, label="working", now=None):
        from untether.transport import RenderedMessage

        self.rendered.append(state)
        return RenderedMessage(text=state.background or "")

    def render_final(self, state, *, elapsed_s, status, answer):  # pragma: no cover
        raise AssertionError


def _edits(presenter: _Presenter, transport: FakeTransport) -> ProgressEdits:
    return ProgressEdits(
        transport=transport,
        presenter=presenter,  # type: ignore[arg-type]
        channel_id=1,
        progress_ref=MessageRef(channel_id=1, message_id=5),
        tracker=ProgressTracker(engine="claude"),
        started_at=0.0,
        clock=lambda: 10.0,
        last_rendered=None,
    )


async def test_progress_render_includes_background_block() -> None:
    presenter = _Presenter()
    transport = FakeTransport()
    edits = _edits(presenter, transport)
    edits.background_provider = lambda: "⏳ background (1)"
    edits._bump_heartbeat()
    with anyio.move_on_after(0.5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(edits._run_loop, tg)
            while not presenter.rendered:
                await anyio.sleep(0.01)
            tg.cancel_scope.cancel()
    assert presenter.rendered[0].background == "⏳ background (1)"
    assert transport.edit_calls[0]["message"].text == "⏳ background (1)"


async def test_broken_provider_never_breaks_the_render() -> None:
    presenter = _Presenter()
    edits = _edits(presenter, FakeTransport())

    def boom() -> str:
        raise RuntimeError("x")

    edits.background_provider = boom
    assert edits._background_block() is None


def test_heartbeat_refreshes_while_background_tasks_live() -> None:
    edits = _edits(_Presenter(), FakeTransport())
    edits.background_provider = lambda: "⏳ background (1)"
    before = edits.event_seq
    edits._heartbeat_tick()
    assert edits.event_seq == before + 1
    # Once the final answer is being delivered the block stops repainting.
    edits._finalizing = True
    edits._heartbeat_tick()
    assert edits.event_seq == before + 1


def test_heartbeat_quiet_without_background_tasks() -> None:
    edits = _edits(_Presenter(), FakeTransport())
    edits.background_provider = lambda: None
    before = edits.event_seq
    edits._heartbeat_tick()
    assert edits.event_seq == before


# ── post-result status message ─────────────────────────────────────────────


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _panel(
    transport: FakeTransport, clock: _Clock, tmp_path: Path | None = None
) -> BackgroundStatusPanel:
    return BackgroundStatusPanel(
        transport=transport,
        channel_id=123,
        clock=clock,
        persistence_path=None if tmp_path is None else tmp_path / "ap.json",
    )


async def test_status_message_lifecycle(tmp_path: Path) -> None:
    """create → throttled edit → early edit on a completion → finalise."""
    from untether.telegram.progress_persistence import load_active_progress

    transport = FakeTransport()
    clock = _Clock()
    agent = _agent(started=clock.t - 60)
    bash = _bash(started=clock.t - 30)
    panel = _panel(transport, clock, tmp_path)
    panel.track([agent, bash])
    assert await panel.open(MessageRef(channel_id=123, message_id=10))

    sent = transport.send_calls[0]
    assert sent["options"].notify is False
    assert sent["options"].reply_to.message_id == 10
    assert "entities" not in sent["message"].extra  # plain text
    assert sent["message"].text.splitlines()[0] == "⏳ background (2)"
    assert load_active_progress(tmp_path / "ap.json") == {
        "123:1": {"chat_id": 123, "message_id": 1}
    }

    # Nothing changed and the throttle hasn't elapsed: no edit.
    clock.t += 10
    await panel.sync([agent, bash])
    assert transport.edit_calls == []
    # The throttle elapsed: refresh elapsed / tokens.
    clock.t += 21
    agent.last_usage = {"total_tokens": 61_000, "tool_uses": 9}
    await panel.sync([agent, bash])
    assert len(transport.edit_calls) == 1
    assert "61k tok · 9 tools" in transport.edit_calls[-1]["message"].text

    # A task finishing edits early (only the min-edit spacing applies).
    clock.t += 3
    bash.status, bash.ended_at = "completed", clock.t
    await panel.sync([agent, bash])
    assert len(transport.edit_calls) == 2
    text = transport.edit_calls[-1]["message"].text
    assert text.splitlines()[0] == "⏳ background (1) · 1 done"
    assert "✅ gh run watch · 1m04s" in text

    # The set empties: finalised, persistence entry dropped.
    clock.t += 5
    agent.status, agent.ended_at = "completed", clock.t
    await panel.sync([agent, bash])
    final = transport.edit_calls[-1]["message"].text
    assert final.splitlines()[0] == "✅ all 2 background tasks done"
    assert "✅ verifier · 1m39s · 61k tok" in final
    assert panel.finalised
    assert load_active_progress(tmp_path / "ap.json") == {}
    # Finalised panels don't edit again.
    await panel.sync([agent, bash])
    assert transport.edit_calls[-1]["message"].text == final


async def test_early_edit_respects_min_spacing() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a, b = _bash("b1", started=clock.t), _bash("b2", "second", started=clock.t)
    panel = _panel(transport, clock)
    panel.track([a, b])
    await panel.open(None)
    clock.t += 0.5
    a.status, a.ended_at = "completed", clock.t
    await panel.sync([a, b])
    assert transport.edit_calls == []  # too soon after the last write
    clock.t += 2
    await panel.sync([a, b])
    assert len(transport.edit_calls) == 1


async def test_panel_picks_up_tasks_launched_later() -> None:
    transport = FakeTransport()
    clock = _Clock()
    first = _bash("b1", started=clock.t)
    panel = _panel(transport, clock)
    panel.track([first])
    await panel.open(None)
    clock.t += 5
    later = _agent("a2", "late agent", started=clock.t)
    await panel.sync([first, later])
    assert "late agent" in transport.edit_calls[-1]["message"].text
    assert transport.edit_calls[-1]["message"].text.startswith("⏳ background (2)")


async def test_panel_row_cap_for_live_and_done() -> None:
    transport = FakeTransport()
    clock = _Clock()
    tasks = [_bash(f"b{i}", f"job {i}", started=float(i)) for i in range(9)]
    panel = _panel(transport, clock)
    panel.max_rows = 3
    panel.track(tasks)
    await panel.open(None)
    lines = transport.send_calls[0]["message"].text.splitlines()
    assert lines[0] == "⏳ background (9)"
    assert lines[4] == "+6 more"
    for t in tasks:
        t.status, t.ended_at = "completed", 50.0
    await panel.finalise()
    final = transport.edit_calls[-1]["message"].text.splitlines()
    assert final[0] == "✅ all 9 background tasks done"
    assert final[1] == "+6 more ended"
    assert len(final) == 5


async def test_close_with_live_tasks_marks_them_stopped_with_reason() -> None:
    transport = FakeTransport()
    clock = _Clock()
    done = _bash("b1", "quick", started=clock.t, status="completed", ended=clock.t)
    live = _agent(started=clock.t)
    panel = _panel(transport, clock)
    panel.tasks = {"b1": done, "a1": live}
    await panel.open(None)
    await panel.finalise("max_hold")
    final = transport.edit_calls[-1]["message"].text
    assert final.splitlines()[0] == (
        "⏹️ background tasks ended · 1 done · 1 stopped (background hold limit reached)"
    )
    assert "⏹️ verifier stopped" in final
    assert "running" not in final


async def test_single_task_final_header() -> None:
    transport = FakeTransport()
    clock = _Clock()
    task = _bash(started=clock.t)
    panel = _panel(transport, clock)
    panel.track([task])
    await panel.open(None)
    task.status, task.ended_at = "completed", clock.t + 1
    await panel.sync([task])
    assert transport.edit_calls[-1]["message"].text.startswith(
        "✅ background task done\n"
    )


class _Store:
    def __init__(self, tasks: list[Any] | None = None) -> None:
        self.tasks = tasks or []


def _manager(
    transport: FakeTransport,
    store: _Store,
    *,
    settings: ProgressSettings | None = None,
    anchor: MessageRef | None = None,
) -> BackgroundStatusManager:
    return BackgroundStatusManager(
        transport=transport,
        channel_id=123,
        tasks_source=lambda: store.tasks,
        anchor_for=lambda _live: anchor,
        settings_source=lambda: settings or ProgressSettings(),
        poll_s=0.01,
    )


async def test_manager_opens_only_with_live_background_work() -> None:
    transport = FakeTransport()
    store = _Store([_bash(status="completed", ended=1.0)])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert transport.send_calls == []
    store.tasks.append(_agent())
    await manager.after_turn()
    assert len(transport.send_calls) == 1
    # A second turn while the panel is active doesn't open another message.
    await manager.after_turn()
    assert len(transport.send_calls) == 1
    assert manager.panels_opened == 1


async def test_manager_respects_show_background_tasks_off() -> None:
    transport = FakeTransport()
    manager = _manager(
        transport,
        _Store([_agent()]),
        settings=ProgressSettings(show_background_tasks=False),
    )
    await manager.after_turn()
    assert transport.send_calls == []


async def test_manager_replies_to_anchor_and_opens_new_panel_for_new_batch() -> None:
    transport = FakeTransport()
    task = _bash(started=0.0)
    store = _Store([task])
    anchor = MessageRef(channel_id=123, message_id=42)
    manager = _manager(transport, store, anchor=anchor)
    await manager.after_turn()
    assert transport.send_calls[0]["options"].reply_to == anchor
    task.status, task.ended_at = "completed", 1.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    # A later turn launches new background work: a fresh status message.
    store.tasks.append(_agent("a9", "second batch"))
    await manager.after_turn()
    assert manager.panels_opened == 2
    assert "second batch" in transport.send_calls[-1]["message"].text


async def test_manager_run_loop_polls_and_aclose_finalises() -> None:
    transport = FakeTransport()
    task = _agent()
    manager = _manager(transport, _Store([task]))
    await manager.after_turn()
    async with anyio.create_task_group() as tg:
        tg.start_soon(manager.run)
        await anyio.sleep(0.05)
        tg.cancel_scope.cancel()
    await manager.aclose("cancel")
    final = transport.edit_calls[-1]["message"].text
    assert final.startswith("⏹️ background tasks ended · 1 stopped (cancelled)")
    await manager.aclose("cancel")  # idempotent
    assert transport.edit_calls[-1]["message"].text == final


async def test_1001_session_died_refinalises_a_message_the_poll_finalised() -> None:
    """The dying CLI ends its tasks as ``failed`` first, so the poll has
    already finalised the message; the runner then marks them stopped and
    the ``died`` reason re-finalises it — ⏹️ stopped, no ❌, no ✅ notice."""
    transport = FakeTransport()
    tasks = [_bash("b1", "sleep 600"), _bash("b2", "watch build", started=1.0)]
    manager = _manager(transport, _Store(tasks))
    await manager.after_turn()
    for task in tasks:
        task.status, task.ended_at = "failed", 5.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert "2 failed" in transport.edit_calls[-1]["message"].text
    for task in tasks:
        task.status = "stopped"  # what the runner does on the death (#1001)
    await manager.session_died(["b1", "b2"])
    final = transport.edit_calls[-1]["message"].text
    assert final.splitlines()[0] == (
        "⏹️ background tasks ended · 2 stopped (session ended unexpectedly)"
    )
    assert "❌" not in final
    edits = len(transport.edit_calls)
    await manager.aclose("died")  # the run's end: nothing more to say
    assert len(transport.edit_calls) == edits
    assert len(transport.send_calls) == 1  # no quiet "done" notice


async def test_1001_session_died_finalises_an_active_message() -> None:
    transport = FakeTransport()
    task = _agent()
    manager = _manager(transport, _Store([task]))
    await manager.after_turn()
    task.status, task.ended_at = "stopped", 5.0
    await manager.session_died(["a1"])
    assert manager.panel is not None and manager.panel.finalised
    assert transport.edit_calls[-1]["message"].text.startswith(
        "⏹️ background tasks ended · 1 stopped (session ended unexpectedly)"
    )


async def test_1001_session_died_leaves_an_unrelated_earlier_message() -> None:
    """A message finalised for an earlier batch (other task ids), or one
    already closed with a reason, is not relabelled."""
    transport = FakeTransport()
    task = _bash("b1", "old job")
    manager = _manager(transport, _Store([task]))
    await manager.after_turn()
    task.status, task.ended_at = "completed", 2.0
    await manager.poll_once()
    edits = len(transport.edit_calls)
    await manager.session_died(["b9"])
    assert len(transport.edit_calls) == edits
    assert manager.panel is not None and manager.panel.close_reason is None
    # No panel at all: a no-op.
    empty = _manager(FakeTransport(), _Store([]))
    await empty.session_died(["b1"])


async def test_manager_hot_reloads_row_cap() -> None:
    transport = FakeTransport()
    tasks = [_bash(f"b{i}", f"job {i}", started=float(i)) for i in range(4)]
    settings = ProgressSettings()
    manager = BackgroundStatusManager(
        transport=transport,
        channel_id=123,
        tasks_source=lambda: tasks,
        anchor_for=lambda _live: None,
        settings_source=lambda: settings,
    )
    await manager.after_turn()
    assert "+" not in transport.send_calls[0]["message"].text
    settings = ProgressSettings(background_tasks_max_rows=2)
    tasks.append(_bash("b9", "job 9", started=9.0))
    await manager.after_turn()
    assert "+3 more" in transport.edit_calls[-1]["message"].text


# ── /ping ─────────────────────────────────────────────────────────────────


def _ping_ctx(chat_id: int) -> CommandContext:
    return CommandContext(
        command="ping",
        text="/ping",
        args_text="",
        args=(),
        message=MessageRef(channel_id=chat_id, message_id=1),
        reply_to=None,
        reply_text=None,
        config_path=None,
        plugin_config={},
        runtime=AsyncMock(),
        executor=AsyncMock(),
    )


async def test_ping_shows_the_chats_live_background_count() -> None:
    token_a = register_live_count_source(77, lambda: 2)
    token_b = register_live_count_source(88, lambda: 5)
    try:
        assert chat_live_background_count(77) == 2
        result = await PING.handle(_ping_ctx(77))
        assert "⏳ background: 2 tasks running" in result.text
    finally:
        unregister_live_count_source(token_a)
        unregister_live_count_source(token_b)
    result = await PING.handle(_ping_ctx(77))
    assert "background" not in result.text


# ── #785 part 2: wake-turn consolidation ─────────────────────────────────────

from untether.background_status import (  # noqa: E402
    FOLD_MAX_CHARS,
    wake_fold_decision,
)


def _decide(**overrides: Any) -> str:
    values: dict[str, Any] = {
        "reason": "task_finished",
        "ok": True,
        "answer": "Sweep one is back; waiting on the others.",
        "substantive_actions": 0,
        "already_announced": False,
        "live_tasks_remaining": 2,
        "batch_announced": False,
    }
    values.update(overrides)
    return wake_fold_decision(**values)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "fold"),
        ({"reason": "unknown"}, "fold"),
        ({"reason": "scheduled_wakeup", "live_tasks_remaining": 0}, "fold"),
        ({"reason": "monitor_event"}, "fold"),
        ({"reason": "followup"}, "not_wake"),
        ({"ok": False}, "error"),
        ({"substantive_actions": 1}, "tools"),
        ({"answer": "x" * (FOLD_MAX_CHARS + 1)}, "long_answer"),
        ({"answer": "x" * FOLD_MAX_CHARS}, "fold"),
        ({"answer": ""}, "fold"),
        # the last task's turn is the report: it breaks out…
        ({"live_tasks_remaining": 0}, "last_task"),
        ({"reason": "unknown", "live_tasks_remaining": 0}, "last_task"),
        # …but its restatement folds once the batch has pushed,
        (
            {
                "live_tasks_remaining": 0,
                "already_announced": True,
                "batch_announced": True,
            },
            "fold",
        ),
        # and carries the push when the report itself folded (raced).
        (
            {"live_tasks_remaining": 0, "already_announced": True},
            "last_task",
        ),
        # after the batch pushed, an unnamed no-op turn folds…
        (
            {"reason": "unknown", "live_tasks_remaining": 0, "batch_announced": True},
            "fold",
        ),
        # …while a genuinely new finish still breaks out.
        ({"live_tasks_remaining": 0, "batch_announced": True}, "last_task"),
        # substantive content always wins over "last task"
        ({"live_tasks_remaining": 0, "substantive_actions": 2}, "tools"),
    ],
)
def test_wake_fold_decision(overrides: dict[str, Any], expected: str) -> None:
    assert _decide(**overrides) == expected


async def _open_panel(transport: FakeTransport, clock: _Clock, *tasks: Any):
    panel = _panel(transport, clock)
    panel.track(tasks)
    await panel.open(None)
    return panel


async def test_fold_puts_the_ack_on_the_task_row_in_full() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    a1.status, a1.ended_at = "completed", clock.t + 60
    ack = "Sweep one is back —\nwaiting on sweep two. " + "y" * 200
    assert await panel.fold(ack, task_ids=["a1"])
    text = transport.edit_calls[-1]["message"].text
    lines = text.splitlines()
    row = lines.index(next(ln for ln in lines if ln.startswith("✅ sweep one ·")))
    assert lines[row + 1] == "   ↳ " + " ".join(ack.split())
    assert not panel.finalised  # sweep two still running


@pytest.mark.parametrize(
    ("ack", "expected"),
    [
        # #891: the panel is plain text — markdown would show as literal marks
        (
            "Scores **29/40 (Good)** and **15/20 (Good)**.",
            "Scores 29/40 (Good) and 15/20 (Good).",
        ),
        (
            "Logged it (`open_questions.md`) and updated `evidence/INDEX.md`.",
            "Logged it (open_questions.md) and updated evidence/INDEX.md.",
        ),
        ("_Done_ — *all* green.", "Done — all green."),
        # …without touching underscores, URLs or a lone asterisk
        (
            "Wrote my_report_v2.md for snake_case_name; 5 * 3 = 15.",
            "Wrote my_report_v2.md for snake_case_name; 5 * 3 = 15.",
        ),
        (
            "See https://example.com/a_b_c?x=1 for details.",
            "See https://example.com/a_b_c?x=1 for details.",
        ),
        # a markdown link keeps its URL, which plain text can't hide
        (
            "Opened [the PR](https://github.com/o/r/pull/7).",
            "Opened the PR (https://github.com/o/r/pull/7).",
        ),
        ("A < B & C > D", "A < B & C > D"),
    ],
)
async def test_fold_strips_markdown_from_the_ack(ack: str, expected: str) -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    a1.status, a1.ended_at = "completed", clock.t + 60
    assert await panel.fold(ack, task_ids=["a1"])
    assert await panel.fold(ack, turn=3)  # unattributed note, same treatment
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    assert f"   ↳ {expected}" in lines
    assert lines[-1] == f"💬 {expected}"


async def test_fold_without_a_task_is_a_note_then_filed_by_the_restatement() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    assert await panel.fold("Sweep one is back.", turn=2)
    assert transport.edit_calls[-1]["message"].text.endswith("💬 Sweep one is back.")
    a1.status, a1.ended_at = "completed", clock.t + 1
    assert await panel.fold(
        "Sweep one finished.",
        task_ids=["a1"],
        already_announced=True,
        announced_turns=[2],
    )
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    row = lines.index(next(ln for ln in lines if ln.startswith("✅ sweep one ·")))
    assert lines[row + 1 : row + 3] == [
        "   ↳ Sweep one is back.",
        "   ↳ Sweep one finished.",
    ]
    assert not any(ln.startswith("💬") for ln in lines)


async def test_985_all_done_drops_interim_notes() -> None:
    """#985: a note folded while tasks still ran is superseded by all-done."""
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    a1.status, a1.ended_at = "completed", clock.t + 1
    interim = "This is only an interim update: sweep two hasn't finished."
    assert await panel.fold(interim, turn=2)
    assert transport.edit_calls[-1]["message"].text.endswith(f"💬 {interim}")
    a2.status, a2.ended_at = "completed", clock.t + 2
    await panel.sync([a1, a2])
    assert panel.finalised
    text = transport.edit_calls[-1]["message"].text
    assert text.startswith("✅ all 2 background tasks done")
    assert "interim update" not in text
    # A later claim of that turn can't resurrect it as a row ack.
    await panel.attribute_turn_notes(["a2"], [2])
    assert "interim update" not in panel.render()


async def test_985_note_folded_after_the_last_task_stays() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    a1.status, a1.ended_at = "completed", clock.t + 1
    assert await panel.fold("Sweep one is in; waiting on two.", turn=2)
    a2.status, a2.ended_at = "completed", clock.t + 2
    assert await panel.fold("Both sweeps are back.", turn=3)
    assert panel.finalised
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    assert lines[0] == "✅ all 2 background tasks done"
    assert lines[-1] == "💬 Both sweeps are back."
    assert not any("waiting on two" in ln for ln in lines)


async def test_985_stopped_batch_keeps_interim_notes() -> None:
    """Only an all-done finish supersedes the notes; a stopped batch keeps
    them (they may say what was still pending)."""
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    a1.status, a1.ended_at = "completed", clock.t + 1
    assert await panel.fold("Sweep two hasn't finished.", turn=2)
    await panel.finalise("cancel")
    assert transport.edit_calls[-1]["message"].text.endswith(
        "💬 Sweep two hasn't finished."
    )


async def _two_task_ack(ack: str, *, end: str = "completed"):
    """Tasks A and B; A finishes and its wake-turn ack folds under its row
    while B still runs; then B ends with ``end``."""
    transport = FakeTransport()
    clock = _Clock()
    a = _bash("ta", "Task A: sleep 40 seconds")
    b = _bash("tb", "Task B: sleep 90 seconds")
    panel = await _open_panel(transport, clock, a, b)
    a.status, a.ended_at = "completed", clock.t + 40
    assert await panel.fold(ack, task_ids=["ta"])
    during = transport.edit_calls[-1]["message"].text
    b.status, b.ended_at = end, clock.t + 90
    await panel.sync([a, b])
    assert panel.finalised
    return during, transport.edit_calls[-1]["message"].text


async def test_989_all_done_drops_an_acks_still_running_claim() -> None:
    """#989: an ack filed under task A said B "is still running" — true when
    it was written, a contradiction under "all 2 background tasks done"."""
    ack = (
        "Task A (sleep 40) finished with exit code 0. "
        "Task B (sleep 90) is still running."
    )
    during, final = await _two_task_ack(ack)
    assert f"   ↳ {ack}" in during.splitlines()  # true while B runs
    lines = final.splitlines()
    assert lines[0] == "✅ all 2 background tasks done"
    assert "still running" not in final
    # The attribution and what the ack says about its own task are kept.
    row = lines.index(next(ln for ln in lines if ln.startswith("✅ Task A")))
    assert lines[row + 1] == "   ↳ Task A (sleep 40) finished with exit code 0."


async def test_989_ack_without_a_running_claim_is_unchanged() -> None:
    ack = "Task A (sleep 40) finished with exit code 0; output saved."
    _during, final = await _two_task_ack(ack)
    assert f"   ↳ {ack}" in final.splitlines()


async def test_989_stopped_batch_keeps_the_ack_as_written() -> None:
    """As #985: only an all-done finish supersedes it."""
    ack = "Task A finished. Task B is still running."
    _during, final = await _two_task_ack(ack, end="killed")
    assert f"   ↳ {ack}" in final.splitlines()


async def test_989_single_task_ack_is_never_trimmed() -> None:
    """With one task on the message there is no other task the ack could be
    stale about (e.g. a server the command left up)."""
    transport = FakeTransport()
    clock = _Clock()
    a = _bash("ta", "start dev server")
    panel = await _open_panel(transport, clock, a)
    a.status, a.ended_at = "completed", clock.t + 5
    ack = "Started it. The server is still running on port 3000."
    assert await panel.fold(ack, task_ids=["ta"])
    assert panel.finalised
    assert f"   ↳ {ack}" in transport.edit_calls[-1]["message"].text.splitlines()


@pytest.mark.parametrize(
    ("ack", "expected"),
    [
        ("A is back. B is still running.", "A is back."),
        ("B hasn't finished yet. A exited 0.", "A exited 0."),
        ("A passed 42/42, while B is still running.", "A passed 42/42."),
        ("A passed 42/42 — B is still in progress.", "A passed 42/42."),
        ("B is still running, but A finished cleanly.", "A finished cleanly."),
        ("A done; B has not yet completed; logs saved.", "A done; logs saved."),
        ("Task B is still running.", ""),
        ("The suite is still failing on test_x.", None),
        ("A finished with exit code 0.", None),
    ],
)
def test_989_drop_still_running_claims(ack: str, expected: str | None) -> None:
    assert drop_still_running_claims(ack) == (ack if expected is None else expected)


async def test_989_ack_that_was_only_the_claim_leaves_no_line() -> None:
    _during, final = await _two_task_ack("Task B is still running.")
    assert "↳" not in final
    assert any(ln.startswith("✅ Task A") for ln in final.splitlines())


async def test_fold_ending_the_last_task_finalises() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1 = _agent("a1", "sweep one")
    panel = await _open_panel(transport, clock, a1)
    a1.status, a1.ended_at = "completed", clock.t + 1
    assert await panel.fold("done.", task_ids=["a1"], already_announced=True)
    assert panel.finalised
    assert transport.edit_calls[-1]["message"].text.startswith(
        "✅ background task done"
    )


async def test_fold_into_a_finalised_status_message_still_edits_it() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1 = _bash("b1", "sleep 20", status="completed", ended=clock.t)
    panel = await _open_panel(transport, clock, _bash("b0", started=clock.t))
    panel.tasks = {"b1": a1}
    await panel.finalise()
    assert await panel.fold("Nothing new since then.")
    assert transport.edit_calls[-1]["message"].text.endswith(
        "💬 Nothing new since then."
    )


async def test_fold_refuses_what_it_cannot_show_in_full() -> None:
    transport = FakeTransport()
    clock = _Clock()
    tasks = [_agent(f"a{i}", f"agent {i}") for i in range(12)]
    panel = await _open_panel(transport, clock, *tasks)
    for i, task in enumerate(tasks):
        task.status, task.ended_at = "completed", clock.t + 1
        ok = await panel.fold("z" * 290 + f" {i}", task_ids=[task.task_id])
        if not ok:
            break
    else:  # pragma: no cover
        raise AssertionError("expected the message to fill up")
    # The refused ack left nothing behind, and every accepted one is shown.
    text = transport.edit_calls[-1]["message"].text
    assert len(text) < 3500
    assert text.count("↳") == i
    assert f" {i}" not in text.split("\n")[-1]


async def test_fold_rows_survive_the_row_cap() -> None:
    transport = FakeTransport()
    clock = _Clock()
    tasks = [_bash(f"b{i}", f"job {i}", started=float(i)) for i in range(8)]
    panel = await _open_panel(transport, clock, *tasks)
    panel.max_rows = 2
    for t in tasks:
        t.status, t.ended_at = "completed", 20.0
    assert await panel.fold("first job ack", task_ids=["b0"])
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    assert "✅ job 0 · 20s" in lines  # the oldest row, kept for its ack
    assert "   ↳ first job ack" in lines
    assert "+6 more ended" in lines


async def test_manager_fold_adds_a_known_task_missing_from_the_message() -> None:
    transport = FakeTransport()
    first = _bash("b1", started=0.0)
    store = _Store([first])
    manager = _manager(transport, store)
    await manager.after_turn()
    late = _agent("a9", "late", status="completed", ended=5.0)
    store.tasks.append(late)
    assert await manager.fold("late one done", task_ids=["a9"])
    text = transport.edit_calls[-1]["message"].text
    assert "✅ late ·" in text and "   ↳ late one done" in text


async def test_manager_fold_without_status_message_is_refused() -> None:
    manager = _manager(FakeTransport(), _Store())
    assert manager.fold_target is None
    assert await manager.fold("ack") is False


def test_consolidate_setting_default_on() -> None:
    assert ProgressSettings().consolidate_wake_turns is True


# ── #801 orphans + #785 quiet-batch notice ─────────────────────────────────

from untether.background_status import live_shown  # noqa: E402


def _owned_bash(tid: str, owner: str | None, *, status: str = "running"):
    task = _bash(tid, f"sub {tid}", status=status)
    task.owned_by_subagent = True
    task.owner_tool_use_id = owner
    return task


def test_live_shown_lists_what_holds_the_session() -> None:
    agent = _agent("a1")
    agent.tool_use_id = "toolu_A"
    covered = _owned_bash("s1", "toolu_A")
    orphan = _owned_bash("s2", "toolu_GONE")
    unknown = _owned_bash("s3", None)
    foreground = _owned_bash("s4", None)
    foreground.is_backgrounded = False
    shown = live_shown([agent, covered, orphan, unknown, foreground])
    assert [t.task_id for t in shown] == ["a1", "s2", "s3"]
    # Once the agent has ended, its own task is listed on its own.
    agent.status = "completed"
    assert [t.task_id for t in live_shown([agent, covered])] == ["s1"]


def test_block_lists_an_orphaned_subagent_task() -> None:
    block = render_background_block([_owned_bash("s2", None)], now=5.0)
    assert block is not None
    assert block.split("  \n")[1] == "🐚 sub s2 · 5s"


def _quiet_manager(transport, store, clock, idle):
    return BackgroundStatusManager(
        transport=transport,
        channel_id=123,
        tasks_source=lambda: store.tasks,
        anchor_for=lambda _live: MessageRef(channel_id=123, message_id=10),
        settings_source=lambda: ProgressSettings(),
        clock=clock,
        idle_source=lambda: idle["v"],
        quiet_notice_idle_s=5.0,
    )


async def _folded_then_done(manager, store, clock):
    await manager.after_turn()
    b1, b2 = store.tasks
    b1.status, b1.ended_at = "completed", clock.t
    assert await manager.fold("b1 done", task_ids=["b1"])
    b2.status, b2.ended_at = "completed", clock.t
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised


async def test_quiet_batch_pushes_one_notice_after_idle() -> None:
    transport = FakeTransport()
    clock = _Clock()
    store = _Store([_bash("b1"), _bash("b2", "other")])
    idle = {"v": False}
    manager = _quiet_manager(transport, store, clock, idle)
    await _folded_then_done(manager, store, clock)
    pushed = lambda: [c for c in transport.send_calls if c["options"].notify]  # noqa: E731
    await manager.poll_once()
    assert pushed() == []  # a turn is still running: it may break out
    idle["v"] = True
    await manager.poll_once()
    clock.t += 4
    await manager.poll_once()
    assert pushed() == []
    clock.t += 1.5
    await manager.poll_once()
    assert len(pushed()) == 1
    notice = pushed()[0]
    assert notice["message"].text == "✅ all 2 background tasks done"
    assert notice["options"].reply_to.message_id == 10
    clock.t += 30
    await manager.poll_once()
    await manager.aclose(None)
    assert len(pushed()) == 1  # once only


async def test_no_quiet_notice_when_a_wake_turn_pushed() -> None:
    transport = FakeTransport()
    clock = _Clock()
    store = _Store([_bash("b1"), _bash("b2", "other")])
    manager = _quiet_manager(transport, store, clock, {"v": True})
    await _folded_then_done(manager, store, clock)
    manager.note_breakout()
    clock.t += 10
    await manager.poll_once()
    await manager.poll_once()
    await manager.aclose(None)
    assert not [c for c in transport.send_calls if c["options"].notify]


@pytest.mark.parametrize(("reason", "sent"), [("idle_no_tasks", 1), ("cancel", 0)])
async def test_run_end_sends_an_owed_quiet_notice(reason: str, sent: int) -> None:
    transport = FakeTransport()
    clock = _Clock()
    store = _Store([_bash("b1"), _bash("b2", "other")])
    manager = _quiet_manager(transport, store, clock, {"v": False})
    await _folded_then_done(manager, store, clock)
    await manager.aclose(reason)
    assert len([c for c in transport.send_calls if c["options"].notify]) == sent


# ── #813: read-only acks fold; unattributed acks stay under their own task ──

from untether.background_status import (  # noqa: E402
    COLLECTION_FOLD_MAX,
    count_substantive_actions,
    is_collection_action,
)
from untether.model import Action  # noqa: E402
from untether.runners.claude import _tool_kind_and_title  # noqa: E402

_TOOL_INPUTS: dict[str, dict[str, Any]] = {
    "Read": {"file_path": "/tmp/task.output"},
    "Glob": {"pattern": "*.md"},
    "Grep": {"pattern": "TODO"},
    "TaskOutput": {"task_id": "a1"},
    "Write": {"file_path": "/tmp/x.md", "content": "x"},
    "Edit": {"file_path": "/tmp/x.md"},
    "Bash": {"command": "ls"},
}


def _tool(name: str, n: int = 0) -> Action:
    raw = _TOOL_INPUTS.get(name, {})
    kind, title = _tool_kind_and_title(name, raw)
    return Action(
        id=f"toolu_{name}_{n}",
        kind=kind,
        title=title,
        detail={"name": name, "input": raw},
    )


def _note() -> Action:
    return Action(id="note_1", kind="note", title="thinking", detail={})


def _approval() -> Action:
    return Action(
        id="ctrl_1",
        kind="warning",
        title="Permission required",
        detail={"request_id": "req_1", "inline_keyboard": {"buttons": []}},
    )


@pytest.mark.parametrize("name", ["Read", "Glob", "Grep", "TaskOutput"])
def test_813_readonly_collection_ack_folds(name: str) -> None:
    actions = [_note(), _tool(name)]
    assert is_collection_action(actions[1])
    assert count_substantive_actions(actions) == 0
    assert _decide(substantive_actions=count_substantive_actions(actions)) == "fold"


@pytest.mark.parametrize(
    "names",
    [["Write"], ["Edit"], ["Bash"], ["Read", "Bash"], ["Read", "approval"]],
    ids=["write", "edit", "bash", "read+bash", "read+approval"],
)
def test_813_write_or_bash_breaks_out(names: list[str]) -> None:
    actions = [_approval() if n == "approval" else _tool(n) for n in names]
    assert count_substantive_actions(actions) >= 1
    assert _decide(substantive_actions=count_substantive_actions(actions)) == "tools"


def test_813_collection_cap_breaks_out() -> None:
    at_cap = [_tool("Read", i) for i in range(COLLECTION_FOLD_MAX)]
    assert count_substantive_actions(at_cap) == 0
    over = [_tool("Read", i) for i in range(COLLECTION_FOLD_MAX + 1)]
    assert count_substantive_actions(over) == COLLECTION_FOLD_MAX + 1
    assert _decide(substantive_actions=count_substantive_actions(over)) == "tools"
    # The name alone never makes a collection call: a write kind doesn't.
    spoof = Action(id="x", kind="file_change", title="x", detail={"name": "Read"})
    assert not is_collection_action(spoof)


async def test_813_unattributed_ack_claimed_by_its_own_turn_not_latest() -> None:
    """The QA misfile: two unnamed acks (turns 4 and 5), then a3's own turn
    restates its finish. a3's end was paired with turn 4 — so turn 4's ack
    moves under a3, while turn 5's (the latest) stays put until a4 claims it."""
    transport = FakeTransport()
    clock = _Clock()
    a3 = _agent("a3", "agent three")
    a4 = _agent("a4", "agent four")
    a5 = _agent("a5", "agent five")
    panel = await _open_panel(transport, clock, a3, a4, a5)
    assert await panel.fold("Agent three is in.", turn=4)
    assert await panel.fold("Agent four is in.", turn=5)
    a3.status, a3.ended_at = "completed", clock.t + 1
    a4.status, a4.ended_at = "completed", clock.t + 2
    assert await panel.fold(
        "Agent three filed.",
        task_ids=["a3"],
        already_announced=True,
        turn=6,
        announced_turns=[4],
    )
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    row = lines.index(next(ln for ln in lines if ln.startswith("✅ agent three ·")))
    assert lines[row + 1 : row + 3] == [
        "   ↳ Agent three is in.",
        "   ↳ Agent three filed.",
    ]
    assert "💬 Agent four is in." in lines
    # a4's own turn broke out (tools, say): its paired ack is still filed.
    await panel.attribute_turn_notes(["a4"], [5])
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    row = lines.index(next(ln for ln in lines if ln.startswith("✅ agent four ·")))
    assert lines[row + 1] == "   ↳ Agent four is in."
    assert not any(ln.startswith("💬") for ln in lines)


async def test_813_no_turn_key_leaves_note_unattributed() -> None:
    transport = FakeTransport()
    clock = _Clock()
    a1, a2 = _agent("a1", "sweep one"), _agent("a2", "sweep two")
    panel = await _open_panel(transport, clock, a1, a2)
    assert await panel.fold("One of them is back.", turn=3)
    a1.status, a1.ended_at = "completed", clock.t + 1
    # Nothing paired a1's end with a turn: the latest note is NOT claimed.
    assert await panel.fold(
        "Sweep one finished.", task_ids=["a1"], already_announced=True, turn=4
    )
    edits = len(transport.edit_calls)
    await panel.attribute_turn_notes(["a1"], [])
    assert len(transport.edit_calls) == edits  # nothing changed, no edit
    lines = transport.edit_calls[-1]["message"].text.splitlines()
    assert "💬 One of them is back." in lines
    assert "   ↳ One of them is back." not in lines
    # A refused fold rolls its turn key back too — nothing is lost or left.
    assert not await panel.fold("z " * 2000, turn=9)
    assert await panel.fold("Sweep two finished.", task_ids=["a2"], turn=10)
    await panel.attribute_turn_notes(["a2"], [9])
    assert "💬 One of them is back." in (
        transport.edit_calls[-1]["message"].text.splitlines()
    )


# ── #1950: task identity across panel, wake and task map ─────────────────────


async def test_1950_finalised_panel_rejects_foreign_task_and_preserves_batch_noops() -> (
    None
):
    """#1950: after Batch 1's panel finalises, a turn naming a foreign task
    outside that panel must never inherit its breakouts or fold into it, while
    Batch 1's own tasks and unattributed #785 no-ops still target it."""
    transport = FakeTransport()
    b1 = _bash("b1", "batch one", started=0.0)
    store = _Store([b1])
    manager = _manager(transport, store)
    await manager.after_turn()
    b1.status, b1.ended_at = "completed", 10.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    manager.note_breakout(task_ids=["b1"])
    assert manager.panel.breakouts == 1

    # Batch 1's own tasks and unattributed no-ops still target panel.
    assert manager.fold_target_for() is manager.panel
    assert manager.fold_target_for(task_ids=["b1"]) is manager.panel

    # Batch 2 launches and finishes rapidly outside Panel 1.
    b2 = _bash("b2", "batch two rapid", started=20.0, status="completed", ended=21.0)
    b2.origin_turn = 3
    store.tasks.append(b2)
    edits_before = len(transport.edit_calls)

    assert manager.fold_target_for(task_ids=["b2"]) is None
    assert await manager.fold("b2 done.", task_ids=["b2"]) is False
    assert "b2" not in manager.panel.tasks
    assert len(transport.edit_calls) == edits_before
    manager.note_breakout(task_ids=["b2"])
    assert manager.panel.breakouts == 1
    # Explicit Batch 1 tasks and unattributed #785 no-ops still target Panel 1.
    assert manager.fold_target_for(task_ids=["b1"]) is manager.panel
    assert manager.fold_target_for() is manager.panel
    assert await manager.fold("Still nothing new.") is True


async def test_1950_revived_task_outside_finalised_panel_is_new_instance() -> None:
    """#1950 x #801: a task on a finalised panel that is later revived reuses
    its ``task_id`` with a higher ``revived_count`` — a distinct run instance."""
    transport = FakeTransport()
    a1 = _agent("a1", "sweep one", started=0.0)
    store = _Store([a1])
    manager = _manager(transport, store)
    await manager.after_turn()
    a1.status, a1.ended_at = "completed", 10.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert manager.panel.owns_task("a1", a1) is True
    assert manager.fold_target_for(task_ids=["a1"]) is manager.panel

    # Revived in a later turn and finishes rapidly.
    a1.revived_count = 1
    a1.origin_turn = 3
    a1.started_at, a1.ended_at = 20.0, 21.0
    assert manager.panel.owns_task("a1", a1) is False
    assert manager.fold_target_for(task_ids=["a1"]) is None
    assert await manager.fold("revived done", task_ids=["a1"]) is False
    manager.note_breakout(task_ids=["a1"])
    assert manager.panel.breakouts == 0


async def test_1950_new_panel_owns_its_own_batch_and_folds_own_noops() -> None:
    """A later panel owns only its own batch's tasks, rejecting earlier batch
    ids while still folding its own unattributed #785 no-ops."""
    transport = FakeTransport()
    a1 = _bash("a1", "batch one", started=0.0, status="completed", ended=5.0)
    b2 = _bash("b2", "rapid two", started=10.0, status="completed", ended=11.0)
    c3 = _bash("c3", "batch three", started=20.0, status="running")
    store = _Store([a1, b2, c3])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert manager.panel is not None
    c3.status, c3.ended_at = "completed", 30.0
    await manager.poll_once()
    assert manager.panel.finalised
    manager.note_breakout(task_ids=["c3"])

    assert manager.fold_target_for() is manager.panel
    assert manager.fold_target_for(task_ids=["c3"]) is manager.panel
    assert manager.fold_target_for(task_ids=["a1"]) is None
    assert manager.fold_target_for(task_ids=["b2"]) is None
    assert await manager.fold("Nothing new for batch three.") is True
    assert transport.edit_calls[-1]["message"].text.endswith(
        "💬 Nothing new for batch three."
    )


async def test_1950_active_panel_still_owns_batch_and_accepts_late_fold() -> None:
    transport = FakeTransport()
    b1 = _bash("b1", "live job", started=0.0, status="running")
    store = _Store([b1])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert manager.panel is not None
    b2 = _bash("b2", "fast sibling", started=1.0, status="completed", ended=2.0)
    store.tasks.append(b2)
    assert manager.fold_target_for(task_ids=["b2"]) is manager.panel
    assert await manager.fold("fast sibling ack", task_ids=["b2"]) is True
    assert "b2" in manager.panel.tasks


async def test_1950_mixed_owned_and_foreign_task_ids_never_fold_onto_finalised_panel() -> (
    None
):
    """#1950: a mixed turn naming both an owned task and a foreign task never
    folds onto the earlier finalised panel, yet still credits the matching
    panel's real push via ``note_breakout``."""
    transport = FakeTransport()
    b1 = _bash("b1", "batch one", started=0.0)
    store = _Store([b1])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert await manager.fold("b1 ack", task_ids=["b1"]) is True
    b1.status, b1.ended_at = "completed", 5.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert manager.panel.owes_quiet_notice is True

    b2 = _bash("b2", "batch two", started=6.0, status="completed", ended=7.0)
    store.tasks.append(b2)
    assert manager.fold_target_for(task_ids=["b1", "b2"]) is None
    assert await manager.fold("mixed finish", task_ids=["b1", "b2"]) is False
    manager.note_breakout(task_ids=["b1", "b2"])
    assert manager.panel.breakouts == 1
    assert manager.panel.owes_quiet_notice is False


async def test_1950_quiet_panel_after_unpanelled_breakout_folds_unknown_noop_without_cancelling_quiet_notice() -> (
    None
):
    """#1950 x #785: when an older finalised panel has 0 breakouts (owes a
    quiet notice) and an unpanelled rapid task pushes, a subsequent unattributed
    turn sees ``is_batch_announced(...) is True`` without incrementing the old
    panel's breakouts — while Batch 1's own ids and later unrelated rapid tasks
    keep their distinct semantics, and opening a new panel resets the flag."""
    transport = FakeTransport()
    a1 = _bash("a1", "batch one", started=0.0)
    store = _Store([a1])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert await manager.fold("a1 ack", task_ids=["a1"]) is True
    a1.status, a1.ended_at = "completed", 5.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True
    assert manager.is_batch_announced(manager.panel, task_ids=[]) is False

    # Unpanelled rapid task b2 pushes: leaves Panel 1 quiet (breakouts=0)
    # while marking the unpanelled batch announced for unattributed no-ops.
    b2 = _bash("b2", "rapid two", started=6.0, status="completed", ended=7.0)
    store.tasks.append(b2)
    manager.note_breakout(task_ids=["b2"])
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True
    assert manager.is_batch_announced(manager.panel, task_ids=[]) is True
    assert manager.is_batch_announced(manager.panel, task_ids=["a1"]) is False
    assert manager.fold_target_for(task_ids=["b3"]) is None

    # Even an unattributed breakout afterwards must not steal Panel 1's quiet notice.
    manager.note_breakout(task_ids=[])
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True

    # Opening a new panel resets the unpanelled-announced latch for the new batch.
    c3 = _bash("c3", "batch three", started=10.0, status="running")
    store.tasks.append(c3)
    await manager.after_turn()
    assert manager.panel is not None and not manager.panel.finalised
    c3.status, c3.ended_at = "completed", 15.0
    await manager.poll_once()
    assert manager.panel.finalised
    assert manager.is_batch_announced(manager.panel, task_ids=[]) is False


async def test_1950_reported_generation_matches_and_credits_finalised_panel_after_revival() -> (
    None
):
    """#1950 (b): after a two-task gen-0 panel finalises quietly (0 breakouts)
    and one task revives and finishes gen 1, ``fold_target_for`` and
    ``note_breakout`` match and credit only the reported generation — a gen-1
    report never folds into or credits the gen-0 panel, a gen-0 report still
    matches and discharges the gen-0 panel's quiet notice, and a mixed
    gen-0/gen-1 turn refuses to fold while crediting the gen-0 panel and
    marking the unpanelled gen-1 breakout."""
    transport = FakeTransport()
    a1 = _agent("a1", "batch one", started=0.0)
    a2 = _agent("a2", "batch one b", started=0.0)
    store = _Store([a1, a2])
    manager = _manager(transport, store)
    await manager.after_turn()
    a1.status, a1.ended_at = "completed", 5.0
    assert await manager.fold("a1 done, waiting on a2.", task_ids=["a1"]) is True
    a2.status, a2.ended_at = "completed", 8.0
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True

    # a2 revives and finishes gen 1 while the gen-0 panel is already finalised.
    a2.revived_count = 1
    a2.started_at, a2.ended_at = 9.0, 10.0

    # True gen-1 report cannot fold into or credit the gen-0 panel.
    assert manager.fold_target_for(task_ids=["a2"], task_generations={"a2": 1}) is None
    assert (
        await manager.fold("gen 1 finish", task_ids=["a2"], task_generations={"a2": 1})
        is False
    )
    manager.note_breakout(task_ids=["a2"], task_generations={"a2": 1})
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True
    assert manager.is_batch_announced(manager.panel, task_ids=[]) is True
    assert manager.is_batch_announced(manager.panel, task_ids=["a2"]) is False

    # Mixed [a1@0, a2@1] refuses to fold, yet credits gen-0 panel via a1@0.
    assert (
        manager.fold_target_for(
            task_ids=["a1", "a2"], task_generations={"a1": 0, "a2": 1}
        )
        is None
    )

    # Gen-0 report for a2 STILL matches the gen-0 panel and discharges its notice.
    assert (
        manager.fold_target_for(task_ids=["a2"], task_generations={"a2": 0})
        is manager.panel
    )
    manager.note_breakout(task_ids=["a2"], task_generations={"a2": 0})
    assert manager.panel.breakouts == 1
    assert manager.panel.owes_quiet_notice is False

    # Older callers omitting task_generations keep live-generation fallback.
    assert manager.fold_target_for(task_ids=["a2"]) is None


async def test_1950_rapid_revival_before_finalise_keeps_gen_zero_panel_ownership() -> (
    None
):
    """#1950 (b): if an active gen-0 panel has not yet polled when a task ends
    gen 0, revives and finishes gen 1 rapidly without ever being seen live at
    gen 1, finalising the panel still snapshots gen 0 so a gen-1 report never
    folds into it."""
    transport = FakeTransport()
    a1 = _agent("a1", "batch one", started=0.0)
    a2 = _agent("a2", "batch one b", started=0.0)
    store = _Store([a1, a2])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert manager.panel is not None
    a1.status, a1.ended_at = "completed", 5.0
    a2.status, a2.ended_at = "completed", 6.0
    # a2 revives and completes gen 1 rapidly before poll_once/after_turn runs.
    a2.revived_count = 1
    a2.started_at, a2.ended_at = 7.0, 8.0
    await manager.after_turn()
    assert manager.panel.finalised
    assert (
        manager.fold_target_for(task_ids=["a2"], task_generations={"a2": 0})
        is manager.panel
    )
    assert manager.fold_target_for(task_ids=["a2"], task_generations={"a2": 1}) is None


async def test_1950_unpanelled_announced_tracks_reported_generations_and_pushed_turns() -> (
    None
):
    """#1950: when opening a new panel fails behind an older quiet finalised
    panel, ``is_unpanelled_announced`` distinguishes a silently folded paired
    turn (False -> first report promotes and pushes) from a genuinely pushed
    task/generation or genuinely pushed paired turn (True -> deduped), while
    leaving the older quiet panel's owed notice, newer generations and
    unrelated tasks unaffected."""
    transport = FakeTransport()
    a1 = _agent("a1", "batch one", started=0.0)
    store = _Store([a1])
    manager = _manager(transport, store)
    await manager.after_turn()
    a1.status, a1.ended_at = "completed", 5.0
    assert await manager.fold("a1 ack", task_ids=["a1"]) is True
    await manager.poll_once()
    assert manager.panel is not None and manager.panel.finalised
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True

    # Task c1 runs without a panel; Turn 4 folded silently (never called note_breakout).
    c1 = _agent("c1", "task C", started=6.0, status="completed", ended=8.0)
    store.tasks.append(c1)
    assert manager.fold_target_for(task_ids=["c1"], task_generations={"c1": 0}) is None
    assert (
        manager.is_unpanelled_announced(
            task_ids=["c1"], task_generations={"c1": 0}, announced_turns=[4]
        )
        is False
    )

    # First meaningful completion for c1@0 pushes via note_breakout(turn=5).
    manager.note_breakout(task_ids=["c1"], task_generations={"c1": 0}, turn=5)
    assert manager.panel.breakouts == 0
    assert manager.panel.owes_quiet_notice is True
    # Repeat for c1@0 is deduped even if it still carries announced_turns=[4].
    assert (
        manager.is_unpanelled_announced(
            task_ids=["c1"], task_generations={"c1": 0}, announced_turns=[4]
        )
        is True
    )
    # Revived c1@1 and unrelated d1@0 are NOT suppressed by c1@0's push.
    assert (
        manager.is_unpanelled_announced(
            task_ids=["c1"], task_generations={"c1": 1}, announced_turns=[6]
        )
        is False
    )
    assert (
        manager.is_unpanelled_announced(
            task_ids=["d1"], task_generations={"d1": 0}, announced_turns=[6]
        )
        is False
    )
    # A task paired only with a genuinely pushed turn (turn 5) IS deduped,
    # whereas mixed pushed+folded turns ([5, 6]) still promote.
    assert (
        manager.is_unpanelled_announced(
            task_ids=["d1"], task_generations={"d1": 0}, announced_turns=[5]
        )
        is True
    )
    assert (
        manager.is_unpanelled_announced(
            task_ids=["d1"], task_generations={"d1": 0}, announced_turns=[5, 6]
        )
        is False
    )


async def test_1950_folded_revival_on_active_panel_updates_generation_monotonically() -> (
    None
):
    """#1950: when an active panel tracks A and B at gen 0, A completes a
    revival (gen 1) between polls while B is still live, and the panel accepts
    a folded report for A at gen 1, a delayed A@0 fold must not overwrite A@1
    and finalisation must snapshot A@1 (while B stays at gen 0). Extra
    unreferenced generation entries are ignored."""
    transport = FakeTransport()
    a1 = _agent("a1", "task A", started=0.0)
    b1 = _agent("b1", "task B", started=0.0)
    store = _Store([a1, b1])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert manager.panel is not None and not manager.panel.finalised

    # A finishes gen 0, revives and finishes gen 1 between polls while B stays live.
    a1.status, a1.ended_at = "completed", 5.0
    a1.revived_count = 1
    a1.started_at, a1.ended_at = 6.0, 7.0

    # Accepted fold for A@1 advances A's tracked generation (ignoring extra b1 key).
    assert (
        await manager.fold(
            "A gen-1 ack.",
            task_ids=["a1"],
            task_generations={"a1": 1, "b1": 1},
        )
        is True
    )
    assert not manager.panel.finalised
    assert manager.panel._tracked_generations == {"a1": 1, "b1": 0}

    # Delayed A@0 fold must not regress A's tracked generation back to 0.
    assert (
        await manager.fold(
            "Delayed A gen-0 ack.",
            task_ids=["a1"],
            task_generations={"a1": 0},
        )
        is True
    )
    assert manager.panel._tracked_generations == {"a1": 1, "b1": 0}

    # B completes and the panel finalises owning A@1 and B@0.
    b1.status, b1.ended_at = "completed", 10.0
    await manager.poll_once()
    assert manager.panel.finalised
    assert (
        manager.fold_target_for(task_ids=["a1"], task_generations={"a1": 1})
        is manager.panel
    )
    assert manager.fold_target_for(task_ids=["a1"], task_generations={"a1": 0}) is None
    assert (
        manager.fold_target_for(task_ids=["b1"], task_generations={"b1": 0})
        is manager.panel
    )
    assert manager.fold_target_for(task_ids=["b1"], task_generations={"b1": 1}) is None


async def test_1950_folded_revival_immediate_finalisation_and_size_rejection_bounds() -> (
    None
):
    """#1950: an accepted A@1 fold that triggers immediate internal
    finalisation inside ``panel.fold`` updates tracked generation before
    ``finalise()`` snapshots ownership; conversely, a size-rejected A@1 fold
    leaves tracked generation (and any speculatively added ended task)
    untouched so finalisation keeps A@0."""
    # Immediate internal finalisation when B also ended before the A@1 fold.
    transport_imm = FakeTransport()
    a1 = _agent("a1", "task A", started=0.0)
    b1 = _agent("b1", "task B", started=0.0)
    store_imm = _Store([a1, b1])
    mgr_imm = _manager(transport_imm, store_imm)
    await mgr_imm.after_turn()
    assert mgr_imm.panel is not None
    a1.status, a1.ended_at = "completed", 5.0
    a1.revived_count = 1
    a1.started_at, a1.ended_at = 6.0, 7.0
    b1.status, b1.ended_at = "completed", 8.0

    assert (
        await mgr_imm.fold(
            "A gen-1 final ack.",
            task_ids=["a1"],
            task_generations={"a1": 1},
        )
        is True
    )
    assert mgr_imm.panel.finalised
    assert (
        mgr_imm.fold_target_for(task_ids=["a1"], task_generations={"a1": 1})
        is mgr_imm.panel
    )
    assert mgr_imm.fold_target_for(task_ids=["a1"], task_generations={"a1": 0}) is None
    assert (
        mgr_imm.fold_target_for(task_ids=["b1"], task_generations={"b1": 0})
        is mgr_imm.panel
    )

    # Size-rejected fold must not bump A's tracked generation or keep added ended C.
    transport_rej = FakeTransport()
    a2 = _agent("a2", "task A", started=0.0)
    b2 = _agent("b2", "task B", started=0.0)
    store_rej = _Store([a2, b2])
    mgr_rej = _manager(transport_rej, store_rej)
    await mgr_rej.after_turn()
    assert mgr_rej.panel is not None
    a2.status, a2.ended_at = "completed", 5.0
    a2.revived_count = 1
    a2.started_at, a2.ended_at = 6.0, 7.0
    c2 = _agent("c2", "task C", started=6.0, status="completed", ended=7.0)
    store_rej.tasks.append(c2)

    assert (
        await mgr_rej.fold(
            "x" * 3500,
            task_ids=["a2", "c2"],
            task_generations={"a2": 1, "c2": 0},
        )
        is False
    )
    assert "c2" not in mgr_rej.panel.tasks
    assert mgr_rej.panel._tracked_generations == {"a2": 0, "b2": 0}
    b2.status, b2.ended_at = "completed", 10.0
    await mgr_rej.poll_once()
    assert mgr_rej.panel.finalised
    assert (
        mgr_rej.fold_target_for(task_ids=["a2"], task_generations={"a2": 0})
        is mgr_rej.panel
    )
    assert mgr_rej.fold_target_for(task_ids=["a2"], task_generations={"a2": 1}) is None


async def test_1950_foreign_active_recovery_preserves_active_panel_credit_and_sibling_semantics() -> (
    None
):
    """#1950: a recovered ``already_announced`` ``task_finished`` push naming
    only task IDs foreign to a currently active panel records its pushed
    ``(task_id, generation)`` and turn without incrementing the active panel's
    breakouts, while fresh active siblings, mixed owned+foreign turns,
    unattributed turns, own generations, and finalised panels keep existing
    semantics."""
    transport = FakeTransport()
    d1 = _agent("d1", "task D", started=10.0)
    c1 = _bash("c1", "task C", started=0.0, status="completed", ended=2.0)
    store = _Store([c1, d1])
    manager = _manager(transport, store)
    await manager.after_turn()
    assert manager.panel is not None and not manager.panel.finalised
    assert list(manager.panel.tasks) == ["d1"]

    # Recovered already_announced foreign task_finished skips active panel credit.
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=["c1"],
            reason="task_finished",
            already_announced=True,
        )
        is True
    )
    manager.note_breakout(
        task_ids=["c1"],
        task_generations={"c1": 0},
        turn=4,
        already_announced=True,
        reason="task_finished",
    )
    assert manager.panel.breakouts == 0
    assert (
        manager.is_unpanelled_announced(task_ids=["c1"], task_generations={"c1": 0})
        is True
    )
    assert manager.is_unpanelled_announced(task_ids=["x1"], announced_turns=[4]) is True

    # Non-recovery / non-foreign shapes still credit the active panel.
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=["d2"],
            reason="task_finished",
            already_announced=False,
        )
        is False
    )
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=["c1", "d1"],
            reason="task_finished",
            already_announced=True,
        )
        is False
    )
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=[],
            reason="unknown",
            already_announced=True,
        )
        is False
    )
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=["d1"],
            reason="task_finished",
            already_announced=True,
        )
        is False
    )
    manager.note_breakout(
        task_ids=["c1", "d1"],
        task_generations={"c1": 0, "d1": 0},
        turn=5,
        already_announced=True,
        reason="task_finished",
    )
    assert manager.panel.breakouts == 1

    # Finalised panels are never classified as foreign active recoveries.
    d1.status, d1.ended_at = "completed", 15.0
    await manager.poll_once()
    assert manager.panel.finalised
    assert (
        manager.is_foreign_active_recovery(
            manager.panel,
            task_ids=["c1"],
            reason="task_finished",
            already_announced=True,
        )
        is False
    )


async def test_1950_foreign_push_folds_late_noop_and_keeps_own_notice() -> None:
    transport = FakeTransport()
    c = _bash("c", "task C", started=0.0, status="completed", ended=2.0)
    d = _agent("d", "task D", started=10.0)
    manager = _manager(transport, _Store([c, d]))
    await manager.after_turn()
    panel = manager.panel
    assert panel is not None and list(panel.tasks) == ["d"]

    # C's first send failed. Only its long repeat pushed, while D was live.
    manager.note_breakout(
        task_ids=["c"], turn=4, reason="task_finished", already_announced=True
    )
    assert panel.breakouts == 0
    assert not manager.is_batch_announced(panel)

    d.status, d.ended_at = "completed", 15.0
    await manager.poll_once()
    assert panel.finalised
    assert (
        _decide(
            reason="unknown",
            answer="Nothing new.",
            live_tasks_remaining=manager.live_count(),
            batch_announced=manager.is_batch_announced(panel),
        )
        == "fold"
    )
    assert await manager.fold("Nothing new.")
    assert not manager.is_batch_announced(panel, task_ids=["d"])
    assert panel.owes_quiet_notice
    await manager.aclose(None)
    pushed = [call for call in transport.send_calls if call["options"].notify]
    assert len(pushed) == 1
    assert "background task done" in pushed[0]["message"].text
