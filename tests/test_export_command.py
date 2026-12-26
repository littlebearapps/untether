"""Tests for the /export command."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import anyio
import pytest

from untether.commands import CommandContext
from untether.telegram.commands import export as export_mod
from untether.telegram.commands.export import (
    _SESSION_HISTORY,
    ExportCommand,
    _format_export_json,
    _format_export_markdown,
    latest_session_for_chat,
    record_session_event,
    record_session_usage,
    set_session_running,
)


def _reset():
    _SESSION_HISTORY.clear()


CHAT_A = 111
CHAT_B = 222


class TestRecordSessionEvent:
    def setup_method(self):
        _reset()

    def test_records_event(self):
        record_session_event("sess1", {"type": "started"}, channel_id=CHAT_A)
        assert (CHAT_A, "sess1") in _SESSION_HISTORY
        _, events, _ = _SESSION_HISTORY[(CHAT_A, "sess1")]
        assert len(events) == 1
        assert events[0]["type"] == "started"

    def test_accumulates_events(self):
        record_session_event("sess1", {"type": "started"}, channel_id=CHAT_A)
        record_session_event(
            "sess1", {"type": "action", "phase": "started"}, channel_id=CHAT_A
        )
        _, events, _ = _SESSION_HISTORY[(CHAT_A, "sess1")]
        assert len(events) == 2

    def test_records_usage(self):
        record_session_event("sess1", {"type": "started"}, channel_id=CHAT_A)
        record_session_usage("sess1", {"total_cost_usd": 0.15}, channel_id=CHAT_A)
        _, _, usage = _SESSION_HISTORY[(CHAT_A, "sess1")]
        assert usage is not None
        assert usage["total_cost_usd"] == 0.15

    def test_trims_old_sessions(self):
        for i in range(25):
            record_session_event(f"sess{i}", {"type": "started"}, channel_id=CHAT_A)
        assert len(_SESSION_HISTORY) <= 20

    def test_same_session_id_different_chats_are_separate(self):
        record_session_event("sess1", {"type": "started"}, channel_id=CHAT_A)
        record_session_event("sess1", {"type": "started"}, channel_id=CHAT_B)
        assert len(_SESSION_HISTORY) == 2
        assert (CHAT_A, "sess1") in _SESSION_HISTORY
        assert (CHAT_B, "sess1") in _SESSION_HISTORY

    def test_default_channel_id_zero(self):
        record_session_event("sess1", {"type": "started"})
        assert (0, "sess1") in _SESSION_HISTORY


class TestExportChatIsolation:
    """Verify /export only returns sessions from the requesting chat."""

    def setup_method(self):
        _reset()

    @pytest.mark.anyio
    async def test_export_returns_own_chat_session(self):
        import time

        record_session_event(
            "sess_a",
            {"type": "started", "engine": "claude", "title": "opus"},
            channel_id=CHAT_A,
        )
        time.sleep(0.01)
        record_session_event(
            "sess_b",
            {"type": "started", "engine": "opencode", "title": "opencode"},
            channel_id=CHAT_B,
        )

        cmd = ExportCommand()

        @dataclass
        class FakeMessage:
            channel_id: int = CHAT_A
            message_id: int = 1

        @dataclass
        class FakeCtx:
            args_text: str = "json"
            message: FakeMessage = None  # type: ignore[assignment]

            def __post_init__(self):
                if self.message is None:
                    self.message = FakeMessage()

        # Chat A should get sess_a (claude), not sess_b (opencode)
        ctx_a = FakeCtx(message=FakeMessage(channel_id=CHAT_A))
        result_a = await cmd.handle(ctx_a)  # type: ignore[arg-type]
        assert result_a is not None
        assert "claude" in result_a.text.lower() or "sess_a" in result_a.text

        # Chat B should get sess_b (opencode)
        ctx_b = FakeCtx(message=FakeMessage(channel_id=CHAT_B))
        result_b = await cmd.handle(ctx_b)  # type: ignore[arg-type]
        assert result_b is not None
        assert "opencode" in result_b.text.lower() or "sess_b" in result_b.text

    @pytest.mark.anyio
    async def test_export_no_sessions_for_chat(self):
        record_session_event("sess_a", {"type": "started"}, channel_id=CHAT_A)

        cmd = ExportCommand()

        @dataclass
        class FakeMessage:
            channel_id: int = CHAT_B
            message_id: int = 1

        @dataclass
        class FakeCtx:
            args_text: str = "md"
            message: FakeMessage = None  # type: ignore[assignment]

            def __post_init__(self):
                if self.message is None:
                    self.message = FakeMessage()

        ctx = FakeCtx()
        result = await cmd.handle(ctx)  # type: ignore[arg-type]
        assert result is not None
        assert "no session history" in result.text.lower()


class TestFormatExportMarkdown:
    def test_basic_export(self):
        events = [
            {"type": "started", "engine": "claude", "title": "opus"},
            {
                "type": "action",
                "phase": "completed",
                "ok": True,
                "action": {"id": "1", "kind": "tool", "title": "Read file.py"},
            },
            {
                "type": "completed",
                "ok": True,
                "answer": "Done!",
                "error": None,
            },
        ]
        md = _format_export_markdown("test-session", events, None)
        assert "test-session" in md
        assert "Session Started" in md
        assert "Read file.py" in md
        assert "Completed" in md
        assert "Done!" in md

    @staticmethod
    def _command_md(command: str) -> str:
        return _format_export_markdown(
            "s",
            [
                {
                    "type": "action",
                    "phase": "completed",
                    "ok": True,
                    "action": {"id": "1", "kind": "command", "title": command},
                }
            ],
            None,
        )

    @pytest.mark.parametrize(
        ("title", "line"),
        [
            ("⚠️ `project` is ignored.", "- ✓ ⚠️ `project` is ignored."),
            ("Permission resolved", "- ✓ ⚠️ Permission resolved"),
        ],
    )
    def test_warning_gets_one_warning_sign(self, title: str, line: str):
        """#987: a Codex warning title already leads with ⚠️."""
        md = _format_export_markdown(
            "s",
            [
                {
                    "type": "action",
                    "phase": "completed",
                    "ok": True,
                    "action": {"id": "1", "kind": "warning", "title": title},
                }
            ],
            None,
        )
        assert line in md

    def test_command_with_backticks_is_a_safe_code_span(self):
        """#871/#418: an inner backtick can't close the code span."""
        assert "- ✓ `` echo `date` ``" in self._command_md("echo `date`")
        assert "- ✓ `git status`" in self._command_md("git status")

    def test_multiline_command_is_a_fenced_block(self):
        """#871/#418: a heredoc is kept verbatim in a fence it can't close."""
        md = self._command_md("cat <<EOF\nhi `x`\n```\nEOF")
        assert "  ````\n  cat <<EOF\n  hi `x`\n  ```\n  EOF\n  ````" in md

    def test_with_usage(self):
        md = _format_export_markdown(
            "s1",
            [{"type": "completed", "ok": True, "answer": "ok", "error": None}],
            {"total_cost_usd": 0.5, "num_turns": 3, "duration_ms": 10000},
        )
        assert "$0.5" in md
        assert "3 turns" in md

    def test_with_token_counts_no_cost(self):
        """Codex-style usage with only token counts shows token summary."""
        md = _format_export_markdown(
            "s1",
            [{"type": "completed", "ok": True, "answer": "ok", "error": None}],
            {"input_tokens": 5000, "output_tokens": 1200, "cached_input_tokens": 3000},
        )
        assert "5000 in / 1200 out tokens" in md
        assert "Usage:" in md

    def test_with_cost_and_tokens_cost_wins(self):
        """When both cost and tokens are present, show cost not token fallback."""
        md = _format_export_markdown(
            "s1",
            [{"type": "completed", "ok": True, "answer": "ok", "error": None}],
            {"total_cost_usd": 0.05, "input_tokens": 5000, "output_tokens": 1200},
        )
        assert "$0.05" in md
        assert "tokens" not in md

    def test_with_input_tokens_only(self):
        """Token fallback works with only input_tokens (no output)."""
        md = _format_export_markdown(
            "s1",
            [{"type": "completed", "ok": True, "answer": "ok", "error": None}],
            {"input_tokens": 3000},
        )
        assert "3000 in tokens" in md
        assert "out" not in md

    def test_duplicate_started_events_deduplicated(self):
        """Resume runs with same session_id produce duplicate started events;
        only the first should be rendered."""
        events = [
            {"type": "started", "engine": "codex", "title": "Codex"},
            {
                "type": "action",
                "phase": "started",
                "ok": None,
                "action": {"id": "t0", "kind": "turn", "title": "turn started"},
            },
            {"type": "started", "engine": "codex", "title": "Codex"},
            {
                "type": "action",
                "phase": "started",
                "ok": None,
                "action": {"id": "t1", "kind": "turn", "title": "turn started"},
            },
            {"type": "completed", "ok": True, "answer": "done", "error": None},
        ]
        md = _format_export_markdown("codex-sess", events, None)
        assert md.count("Session Started") == 1

    def test_error_export(self):
        events = [
            {
                "type": "completed",
                "ok": False,
                "answer": "",
                "error": "timeout",
            },
        ]
        md = _format_export_markdown("s1", events, None)
        assert "Failed" in md
        assert "timeout" in md

    @pytest.mark.parametrize(
        ("answer", "times"),
        [
            ("too long", 1),
            ("too long\n\nCheck the model id.", 1),
            ("Read 3 files. too long", 2),
        ],
    )
    def test_1815_error_repeated_as_answer_is_listed_once(
        self, answer: str, times: int
    ):
        """OpenCode sends the error as the answer when the model wrote nothing;
        text the model did write stays."""
        events = [
            {"type": "completed", "ok": False, "answer": answer, "error": "too long"}
        ]
        md = _format_export_markdown("s1", events, None)
        assert "Error: too long\n" in md
        assert md.count("too long") == times
        assert ("Read 3 files." in md) is (times == 2)
        assert ("Check the model id." in md) is ("Check" in answer)

    def test_1815_usage_is_not_the_cancelled_runs(self):
        """A cancelled run reports no usage: the figure is an earlier run's."""
        events = [
            {"type": "started", "engine": "opencode", "title": "opencode"},
            {"type": "completed", "ok": True, "answer": "hi", "error": None},
        ]
        usage = {"total_cost_usd": 0.5}
        assert "· last run\n" in _format_export_markdown("s1", events, usage)
        events.append({"type": "cancelled", "reason": "cancelled"})
        md = _format_export_markdown("s1", events, usage)
        assert "**Usage:** $0.5000 · last finished run\n" in md


class TestFormatExportJson:
    def test_produces_valid_json(self):
        import json

        events = [{"type": "started", "engine": "claude", "title": "opus"}]
        result = _format_export_json("s1", events, {"cost": 0.1})
        parsed = json.loads(result)
        assert parsed["session_id"] == "s1"
        assert len(parsed["events"]) == 1
        assert parsed["usage"]["cost"] == 0.1


# --- #417: nested token header, latest = last activity, engine filter -------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        self.now += 1.0
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    from untether.telegram.commands import export as export_mod

    c = _Clock()
    monkeypatch.setattr(export_mod, "time", c)
    _reset()
    yield c
    _reset()


def test_header_nested_tokens_without_cost() -> None:
    """OpenCode's nested usage with no cost still gets a token line."""
    md = _format_export_markdown(
        "s1",
        [{"type": "completed", "ok": True, "answer": "ok", "error": None}],
        {"usage": {"input_tokens": 5000, "output_tokens": 1200}},
    )
    assert "5000 in / 1200 out tokens" in md


def test_latest_session_uses_last_activity(clock: _Clock) -> None:
    record_session_event("A", {"type": "started", "engine": "codex"}, channel_id=CHAT_A)
    record_session_event("B", {"type": "started", "engine": "codex"}, channel_id=CHAT_A)
    record_session_event("A", {"type": "action", "phase": "started"}, channel_id=CHAT_A)
    latest = latest_session_for_chat(CHAT_A)
    assert latest is not None and latest.session_id == "A"
    record_session_usage("B", {"input_tokens": 1}, channel_id=CHAT_A)
    latest = latest_session_for_chat(CHAT_A)
    assert latest is not None and latest.session_id == "B"
    assert latest.usage == {"input_tokens": 1}


def test_latest_session_filters_by_engine(clock: _Clock) -> None:
    record_session_event(
        "cx", {"type": "started", "engine": "codex"}, channel_id=CHAT_A
    )
    record_session_event(
        "cl", {"type": "started", "engine": "claude"}, channel_id=CHAT_A
    )
    codex = latest_session_for_chat(CHAT_A, engine="codex")
    assert codex is not None
    assert (codex.session_id, codex.engine) == ("cx", "codex")
    anything = latest_session_for_chat(CHAT_A)
    assert anything is not None and anything.session_id == "cl"
    assert latest_session_for_chat(CHAT_A, engine="opencode") is None
    assert latest_session_for_chat(CHAT_B) is None


@pytest.mark.anyio
async def test_export_command_selects_latest_after_refactor(clock: _Clock) -> None:
    record_session_event(
        "old", {"type": "started", "engine": "codex", "title": "t"}, channel_id=CHAT_A
    )
    record_session_event(
        "new", {"type": "started", "engine": "codex", "title": "t"}, channel_id=CHAT_A
    )
    # Resume the older session: it becomes the most recently active.
    record_session_event(
        "old",
        {"type": "completed", "ok": True, "answer": "resumed", "error": None},
        channel_id=CHAT_A,
    )

    @dataclass
    class FakeMessage:
        channel_id: int = CHAT_A
        message_id: int = 1

    @dataclass
    class FakeCtx:
        args_text: str = "json"
        message: FakeMessage = None  # type: ignore[assignment]

        def __post_init__(self):
            if self.message is None:
                self.message = FakeMessage()

    result = await ExportCommand().handle(FakeCtx())  # type: ignore[arg-type]
    assert result is not None
    assert result.attachment is not None
    content = result.attachment.content.decode()
    assert '"session_id": "old"' in content
    assert "resumed" in content


def test_trim_evicts_least_recently_active(clock: _Clock) -> None:
    for i in range(20):
        record_session_event(f"s{i}", {"type": "started"}, channel_id=CHAT_A)
    # s0 was created first but is now the most recently active.
    record_session_event("s0", {"type": "action"}, channel_id=CHAT_A)
    record_session_event("s20", {"type": "started"}, channel_id=CHAT_A)
    assert len(_SESSION_HISTORY) == 20
    assert (CHAT_A, "s0") in _SESSION_HISTORY
    assert (CHAT_A, "s1") not in _SESSION_HISTORY


def _start(session_id: str, chat: int, engine: str = "claude") -> None:
    record_session_event(
        session_id, {"type": "started", "engine": engine}, channel_id=chat
    )


def test_1789_busy_chats_keep_a_quiet_chats_latest_sessions(clock: _Clock) -> None:
    _start("old", CHAT_A)
    _start("quiet-claude", CHAT_A)
    _start("quiet-codex", CHAT_A, "codex")
    for i in range(60):
        _start(f"busy{i}", CHAT_B)
    assert len(_SESSION_HISTORY) == 20
    for engine in ("claude", "codex"):  # /usage asks per engine
        latest = latest_session_for_chat(CHAT_A, engine=engine)
        assert latest is not None and latest.session_id == f"quiet-{engine}"
    assert (CHAT_A, "old") not in _SESSION_HISTORY


def test_1789_kept_sessions_are_capped(clock: _Clock) -> None:
    for chat in range(1, 131):
        _start("s", chat)
    assert len(_SESSION_HISTORY) == 100
    assert latest_session_for_chat(30) is None
    assert latest_session_for_chat(31) is not None


def test_1789_a_running_session_is_never_dropped(clock: _Clock) -> None:
    """A long quiet run in a busy forum isn't its chat's latest session."""
    set_session_running("long", True, channel_id=CHAT_A)
    _start("long", CHAT_A)
    for i in range(60):
        _start(f"busy{i}", CHAT_A)
    assert (CHAT_A, "long") in _SESSION_HISTORY
    assert len(_SESSION_HISTORY) == 20
    # Nor by the second cap, which counts each chat's latest.
    for chat in range(1, 131):
        _start("s", chat)
    assert (CHAT_A, "long") in _SESSION_HISTORY
    assert len(_SESSION_HISTORY) == 100
    set_session_running("long", False, channel_id=CHAT_A)
    _start("one more", 500)
    assert (CHAT_A, "long") not in _SESSION_HISTORY


@pytest.mark.anyio
async def test_1789_busy_chat_during_a_quiet_command_keeps_the_whole_run() -> None:
    """The Pi webhook run: 12 minutes in one command, and /export then showed
    "unknown engine" with only the events after it."""
    from tests.factories import action_completed, action_started
    from tests.telegram_fakes import FakeTransport
    from untether.markdown import MarkdownPresenter
    from untether.model import CompletedEvent, ResumeToken
    from untether.runner_bridge import ExecBridgeConfig, IncomingMessage, handle_message
    from untether.runners.mock import Emit, ScriptRunner, Wait

    _reset()
    go_on = anyio.Event()

    async def busy() -> None:
        while (CHAT_A, "long") not in _SESSION_HISTORY:
            await anyio.sleep(0.01)
        await anyio.sleep(0.05)
        for i in range(60):
            _start(f"busy{i}", CHAT_A, "pi")
        go_on.set()

    runner = ScriptRunner(
        [
            Emit(action_started("a1", "command", "sleep 700")),
            Wait(go_on),
            Emit(action_completed("a1", "command", "sleep 700", ok=True)),
            # The end may name another session; "long" still stops counting.
            Emit(
                CompletedEvent(
                    engine="pi",
                    ok=True,
                    answer="DONE",
                    resume=ResumeToken(engine="pi", value="renamed"),
                )
            ),
        ],
        engine="pi",
        resume_value="long",
    )
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(busy)
            await handle_message(
                ExecBridgeConfig(
                    transport=FakeTransport(),
                    presenter=MarkdownPresenter(),
                    final_notify=False,
                ),
                runner=runner,
                incoming=IncomingMessage(channel_id=CHAT_A, message_id=1, text="go"),
                resume_token=None,
            )
    types = [e["type"] for e in _SESSION_HISTORY[(CHAT_A, "long")][1]]
    assert types == ["started", "action", "action", "completed"]
    assert not export_mod._RUNNING


def test_export_usage_header_names_its_scope() -> None:
    """rc15 integration finding: the header showed the last run's cost under a
    transcript of every run; it now says which figure it is."""
    opencode = [{"type": "started", "engine": "opencode", "title": "t"}]
    md = _format_export_markdown("s", opencode, {"total_cost_usd": 0.03})
    assert "**Usage:** $0.0300 · last run" in md
    codex = [{"type": "started", "engine": "codex", "title": "t"}]
    md = _format_export_markdown("s", codex, {"input_tokens": 9, "output_tokens": 2})
    assert "9 in / 2 out tokens · thread total" in md


def test_export_usage_header_labels_mixed_scopes() -> None:
    """#1158: agy reports thread-total tokens but the duration is the last
    run's, so each figure names its own scope instead of one suffix."""
    agy = [{"type": "started", "engine": "antigravity", "title": "t"}]
    usage = {"input_tokens": 24263, "output_tokens": 303, "duration_ms": 38400}
    md = _format_export_markdown("s", agy, usage)
    assert (
        "**Usage:** 38.4s (last run) · 24263 in / 303 out tokens (thread total)" in md
    )
    assert "· thread total\n" not in md
    # Thread-total tokens alone keep the single suffix.
    md = _format_export_markdown("s", agy, {"input_tokens": 9, "output_tokens": 2})
    assert "**Usage:** 9 in / 2 out tokens · thread total" in md
    # A per-run engine keeps one "last run" suffix for every figure.
    pi = [{"type": "started", "engine": "pi", "title": "t"}]
    md = _format_export_markdown(
        "s", pi, {"input_tokens": 9, "output_tokens": 2, "duration_ms": 1500}
    )
    assert "**Usage:** 1.5s · 9 in / 2 out tokens · last run" in md


def test_export_usage_header_claude_session_total_cost() -> None:
    """#1266: Claude's total_cost_usd is session-cumulative, whereas num_turns
    and duration_ms are per-run; /export must not label the running cost total
    as 'last run'."""
    claude = [{"type": "started", "engine": "claude", "title": "t"}]
    usage = {"total_cost_usd": 2.5995, "num_turns": 2, "duration_ms": 5600}
    md = _format_export_markdown("s", claude, usage)
    assert "· last run\n" not in md
    assert "$2.5995 (session total)" in md
    assert "2 turns · 5.6s (last run)" in md
    # Cost alone on Claude should still be labelled session total, not last run.
    md_cost_only = _format_export_markdown("s", claude, {"total_cost_usd": 2.5995})
    assert "**Usage:** $2.5995 · session total" in md_cost_only


# --- #418: /export attaches the full transcript as a document ---------------


@dataclass
class _Msg418:
    channel_id: int = CHAT_A
    message_id: int = 1


@dataclass
class _Ctx418:
    args_text: str = ""
    message: _Msg418 | None = None

    def __post_init__(self):
        if self.message is None:
            self.message = _Msg418()


def _record_long_session(session_id: str = "sess_long") -> str:
    _reset()
    record_session_event(
        session_id,
        {"type": "started", "engine": "claude", "title": "opus"},
        channel_id=CHAT_A,
    )
    for i in range(40):
        record_session_event(
            session_id,
            {
                "type": "action",
                "phase": "completed",
                "ok": True,
                "action": {"kind": "command", "title": f"echo step {i}"},
            },
            channel_id=CHAT_A,
        )
    answer = "".join(f"line {i:04d} lorem ipsum dolor sit amet\n" for i in range(150))
    assert len(answer) > 5000
    record_session_event(
        session_id,
        {"type": "completed", "ok": True, "answer": answer, "error": None},
        channel_id=CHAT_A,
    )
    return answer


@pytest.mark.anyio
async def test_418_export_md_is_attachment() -> None:
    answer = _record_long_session()
    result = await ExportCommand().handle(_Ctx418())  # type: ignore[arg-type]
    assert result is not None and result.attachment is not None
    att = result.attachment
    assert att.filename.startswith("untether-export-claude-sess_long-")
    assert att.filename.endswith(".md")
    content = att.content.decode("utf-8")
    assert answer.strip() in content  # the whole answer, untruncated
    assert "(truncated)" not in content
    assert "echo step 39" in content
    assert len(result.text) <= 1024
    assert "claude" in result.text
    assert "sess_long" in result.text
    assert "Markdown" in result.text
    assert "42 events" in result.text


@pytest.mark.anyio
async def test_418_export_json_is_attachment() -> None:
    import json

    _record_long_session()
    result = await ExportCommand().handle(_Ctx418(args_text="json"))  # type: ignore[arg-type]
    assert result is not None and result.attachment is not None
    assert result.attachment.filename.endswith(".json")
    data = json.loads(result.attachment.content)
    assert data["session_id"] == "sess_long"
    assert len(data["events"]) == 42
    assert "JSON" in result.text


@pytest.mark.anyio
async def test_418_fallback_text_is_inline_preview() -> None:
    _record_long_session()
    result = await ExportCommand().handle(_Ctx418())  # type: ignore[arg-type]
    assert result is not None and result.attachment is not None
    fallback = result.attachment.fallback_text
    assert fallback is not None
    assert fallback.startswith("📄 Session export (42 events, md)")
    assert "couldn't attach" in fallback
    assert len(fallback) <= 3200


@pytest.mark.anyio
async def test_418_filename_sanitised() -> None:
    import re

    _reset()
    record_session_event(
        "a/b:c d", {"type": "started", "engine": "codex"}, channel_id=CHAT_A
    )
    result = await ExportCommand().handle(_Ctx418())  # type: ignore[arg-type]
    assert result is not None and result.attachment is not None
    assert re.match(
        r"^untether-export-[a-z]+-[A-Za-z0-9_-]+-\d{8}-\d{4}\.md$",
        result.attachment.filename,
    )
    assert "a_b_c_d" in result.attachment.filename


def test_418_filename_unknown_engine() -> None:
    from untether.telegram.commands.export import _export_filename

    name = _export_filename(None, "x" * 80, "json")
    assert name.startswith("untether-export-session-" + "x" * 36 + "-")
    assert name.endswith(".json")


@pytest.mark.anyio
async def test_418_no_session_replies_have_no_attachment() -> None:
    _reset()
    result = await ExportCommand().handle(_Ctx418())  # type: ignore[arg-type]
    assert result is not None and result.attachment is None
    # a session with no recorded events
    _SESSION_HISTORY[(CHAT_A, "empty")] = (1.0, [], None)
    result = await ExportCommand().handle(_Ctx418())  # type: ignore[arg-type]
    assert result is not None
    assert result.text == "Session has no recorded events."
    assert result.attachment is None


def _export_via_recorder(engine: str, started: list[tuple[str, dict | None]]) -> str:
    """#1410: record started events through the real bridge recorder."""
    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    factory = EventFactory(engine=engine)
    token = ResumeToken(engine=engine, value="sess-1410")
    for title, meta in started:
        _record_export_event(factory.started(token, title=title, meta=meta), None)
    _, events, usage = _SESSION_HISTORY[(0, "sess-1410")]
    return _format_export_markdown("sess-1410", events, usage)


def test_export_model_from_meta_not_title() -> None:
    md = _export_via_recorder("codex", [("Codex", {"model": "gpt-6.1-sol"})])
    assert "Model: gpt-6.1-sol\n" in md
    assert "Model: Codex" not in md


def test_export_model_from_pi_followup_started() -> None:
    md = _export_via_recorder("pi", [("pi", None), ("pi", {"model": "kimi-k3"})])
    assert "Model: kimi-k3\n" in md
    assert "Model: pi" not in md


def test_export_model_rerouted_last_wins() -> None:
    md = _export_via_recorder(
        "codex",
        [("Codex", {"model": "gpt-6.1-sol"}), ("Codex", {"model": "gpt-6-astra"})],
    )
    assert "Model: gpt-6-astra\n" in md
    assert "gpt-6.1-sol" not in md


def test_export_no_model_line_when_unknown() -> None:
    md = _export_via_recorder("opencode", [("opencode", {"cwd": "/tmp"})])
    assert "## Session Started (opencode)" in md
    assert "Model:" not in md


def test_1516_export_redacts_url_secrets_in_errors_and_titles() -> None:
    """#1516: engine error text recorded for /export is URL-redacted (all engines)."""
    import json

    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    url = "https://status.example.invalid/check?token=rc12FAKEtokenABC&user=x"
    factory = EventFactory(engine="pi")
    token = ResumeToken(engine="pi", value="sess-1516")
    _record_export_event(factory.started(token, title="pi"), None)
    _record_export_event(
        factory.action_completed(
            action_id="retry_1",
            kind="note",
            title=f"retry exhausted: 503 {url}",
            ok=False,
        ),
        token,
    )
    _record_export_event(
        factory.completed_error(
            error=f"503 {url} key sk-rc12FAKEsecretKEY1234567890abcd",
            answer=f"503 {url}",
            resume=token,
        ),
        token,
    )
    _, events, usage = _SESSION_HISTORY[(0, "sess-1516")]
    md = _format_export_markdown("sess-1516", events, usage)
    as_json = json.dumps(events)
    for text in (md, as_json):
        assert "rc12FAKEtokenABC" not in text
        assert "rc12FAKEsecretKEY" not in text  # credential-shaped, as on the card
        assert "status.example.invalid/check?token=" in text


def test_1516_export_keeps_successful_answer_urls() -> None:
    """A successful answer is the agent's own text: its links stay intact."""
    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    url = "https://example.com/search?q=untether"
    factory = EventFactory(engine="pi")
    token = ResumeToken(engine="pi", value="sess-1516b")
    _record_export_event(
        factory.action_completed(
            action_id="fetch_1", kind="tool", title=f"fetch {url}", ok=True
        ),
        token,
    )
    _record_export_event(factory.completed_ok(answer=f"See {url}", resume=token), token)
    _, events, _ = _SESSION_HISTORY[(0, "sess-1516b")]
    assert events[-2]["action"]["title"] == (
        "fetch https://example.com/search?q=[REDACTED]"
    )
    assert events[-1]["answer"] == f"See {url}"


@pytest.mark.parametrize("ok", [True, False])
def test_1715_export_masks_secrets_on_every_action_row(ok: bool) -> None:
    """The ▸, ↻ and ✓/✗ rows of a command are all masked, in both formats."""
    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    factory = EventFactory(engine="codex")
    token = ResumeToken(engine="codex", value="sess-1715")
    fakes = ("sk-ant-api03-FAKE1715aaaaaaaaaaaaaaaa", "github_pat_FAKE1715bbbbbbbbbb")
    title = f'echo "k={fakes[0]} t={fakes[1]}"'
    row = {"action_id": "c1", "kind": "command", "title": title}
    _record_export_event(factory.started(token, title="codex"), None)
    _record_export_event(factory.action_started(**row), token)
    _record_export_event(factory.action_updated(**row), token)
    _record_export_event(factory.action_completed(**row, ok=ok), token)

    _, events, usage = _SESSION_HISTORY[(0, "sess-1715")]
    md = _format_export_markdown("sess-1715", events, usage)
    as_json = _format_export_json("sess-1715", events, usage)
    for text in (md, as_json):
        assert "FAKE1715" not in text
        assert text.count("k=[secret] t=[secret]") == 3


def test_1715_export_leaves_a_successful_answer_as_written() -> None:
    """The card redactor masks every ``name: value`` pair and URL parameter,
    so it would break code and links in the agent's own answer."""
    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    factory = EventFactory(engine="codex")
    token = ResumeToken(engine="codex", value="sess-1715b")
    answer = (
        "def login(user: str, password: str) -> Token: ...\n"
        'api_key = os.environ["OPENAI_API_KEY"]\n'
        "See https://github.com/o/r/issues?q=is%3Aopen&page=2"
    )
    _record_export_event(factory.started(token, title="codex"), None)
    _record_export_event(factory.completed_ok(answer=answer, resume=token), token)
    _, events, _ = _SESSION_HISTORY[(0, "sess-1715b")]
    assert events[-1]["answer"] == answer


def test_1785_export_lists_pi_retries() -> None:
    """The retry rows the card showed, from Pi's own events."""
    import json

    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event
    from untether.runners.pi import PiStreamState, translate_pi_event
    from untether.schemas.pi import decode_event

    _reset()
    token = ResumeToken(engine="pi", value="sess-1785")
    state = PiStreamState(resume=token)
    raw_events: list[dict] = [
        {
            "type": "auto_retry_start",
            "attempt": 1,
            "maxAttempts": 2,
            "delayMs": 2000,
            "errorMessage": "429",
        },
        {
            "type": "auto_retry_start",
            "attempt": 2,
            "maxAttempts": 2,
            "delayMs": 4000,
            "errorMessage": "429",
        },
        {
            "type": "auto_retry_end",
            "success": False,
            "attempt": 2,
            "finalError": "429 limit",
        },
    ]
    for raw in raw_events:
        event = decode_event(json.dumps(raw).encode())
        for evt in translate_pi_event(event, title="pi", meta=None, state=state):
            _record_export_event(evt, token)

    _, events, usage = _SESSION_HISTORY[(0, "sess-1785")]
    md = _format_export_markdown("sess-1785", events, usage)
    rows = [line for line in md.splitlines() if "retry" in line]
    assert rows == [
        "- ▸ retrying provider (attempt 1/2, ~2s delay)",
        "- ✗ retry attempt 1/2 failed",
        "- ▸ retrying provider (attempt 2/2, ~4s delay)",
        "- ✗ retry exhausted: 429 limit",
    ]


def test_1739_export_lists_compactions_but_not_thinking() -> None:
    """#1739: a finished compaction (``detail["compaction"]``) is in both
    formats, once; thinking and every other ``note`` stays out of Markdown."""
    import json

    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    factory = EventFactory(engine="codex")
    token = ResumeToken(engine="codex", value="sess-1739")
    row = {"action_id": "claude.compaction.1", "kind": "note"}
    done = "🗜️ Context compacted"
    events_in = [
        factory.started(token, title="codex"),
        factory.action_completed(
            action_id="t1", kind="note", title="private thought", ok=True
        ),
        factory.action_started(**row, title="🗜️ Compacting context…"),
        # Claude closes the row twice: the plain title, then the token counts.
        factory.action_completed(**row, title=done, ok=True),
        factory.action_completed(
            **row,
            title=f"{done} · 182k → 41k tokens (auto)",
            ok=True,
            detail={"compaction": True},
        ),
        # agy's compaction has no row on the card, so none here either.
        factory.action_completed(
            action_id="agy1",
            kind="telemetry",
            title="agy compaction",
            ok=True,
            detail={"compaction": True},
        ),
    ]
    for evt in events_in:
        _record_export_event(evt, token)

    _, events, usage = _SESSION_HISTORY[(0, "sess-1739")]
    md = _format_export_markdown("sess-1739", events, usage)
    assert f"- ✓ {done} · 182k → 41k tokens (auto)" in md.splitlines()
    assert md.count("Context compacted") == 1
    assert "Compacting context" not in md
    assert "private thought" not in md
    assert "agy compaction" not in md

    exported = json.loads(_format_export_json("sess-1739", events, usage))["events"]
    flagged = [e["action"] for e in exported if e.get("action", {}).get("compaction")]
    assert [a["title"] for a in flagged] == [f"{done} · 182k → 41k tokens (auto)"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine", "compacted"),
    [
        ("codex", "🗜️ Context compacted"),
        ("claude", "🗜️ Context compacted · 182k → 41k tokens (auto)"),
    ],
)
async def test_1739_completed_compaction_is_visible_in_markdown(
    engine: str, compacted: str
) -> None:
    import json

    from untether.events import EventFactory
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event

    _reset()
    factory = EventFactory(engine=engine)
    token = ResumeToken(engine=engine, value="sess-1739")
    events = [
        factory.started(token, title=engine),
        factory.action_started(
            action_id="compaction",
            kind="note",
            title="Compacting context…",
        ),
        factory.action_completed(
            action_id="note", kind="note", title="Thinking fixture", ok=True
        ),
        factory.action_completed(
            action_id="compaction", kind="note", title=compacted, ok=True
        ),
        factory.action_completed(
            action_id="compaction",
            kind="note",
            title=compacted,
            ok=True,
            detail={"compaction": True, "internal": "non-exported fixture metadata"},
        ),
        factory.action_completed(
            action_id="failed-compaction",
            kind="note",
            title="Failed compaction fixture",
            ok=False,
        ),
        factory.completed_ok(answer="Finished.", resume=token),
    ]
    for event in events:
        _record_export_event(event, token, channel_id=CHAT_A)

    command = ExportCommand()
    md = await command.handle(cast(CommandContext, _Ctx418()))
    raw = await command.handle(cast(CommandContext, _Ctx418(args_text="json")))
    assert md is not None and md.attachment is not None
    assert raw is not None and raw.attachment is not None

    text = md.attachment.content.decode()
    assert text.count(f"- ✓ {compacted}") == 1
    assert text.index(compacted) < text.index("Finished.")
    assert "Thinking fixture" not in text
    assert "Compacting context…" not in text
    assert "Failed compaction fixture" not in text
    assert "non-exported fixture metadata" not in text

    payload = json.loads(raw.attachment.content)
    assert len(payload["events"]) == len(events)
    assert "compaction" not in payload["events"][1]["action"]
    assert payload["events"][2]["action"]["title"] == "Thinking fixture"
    assert "compaction" not in payload["events"][3]["action"]
    assert payload["events"][4]["action"]["title"] == compacted
    assert payload["events"][4]["action"]["compaction"] is True
    assert "compaction" not in payload["events"][5]["action"]
    assert "non-exported fixture metadata" not in raw.attachment.content.decode()


def test_1739_claude_and_pi_compaction_rows_reach_the_export() -> None:
    """The rows those runners emit, through the real recorder."""
    from tests.test_claude_compaction import _replay
    from untether.model import ResumeToken
    from untether.runner_bridge import _record_export_event
    from untether.runners.pi import PiStreamState, translate_pi_event
    from untether.schemas import pi as pi_schema

    pi = PiStreamState(resume=ResumeToken(engine="pi", value="s"))
    pi_events = [
        out
        for raw in (
            pi_schema.CompactionStart(reason="threshold"),
            pi_schema.CompactionEnd(result={"tokensBefore": 1200}),
        )
        for out in translate_pi_event(raw, title="pi", meta=None, state=pi)
    ]
    _, claude_events = _replay("claude_compaction_2.1.285.jsonl", live=True)
    for engine, events_in, title in (
        ("claude", claude_events, "🗜️ Context compacted · 51k → 2.2k tokens (manual)"),
        ("pi", pi_events, "context compacted (1,200 tokens)"),
    ):
        _reset()
        token = ResumeToken(engine=engine, value="sess-1739b")
        for evt in events_in:
            _record_export_event(evt, token)
        _, events, usage = _SESSION_HISTORY[(0, "sess-1739b")]
        lines = _format_export_markdown("sess-1739b", events, usage).splitlines()
        assert [x for x in lines if "compact" in x.lower()] == [f"- ✓ {title}"]
