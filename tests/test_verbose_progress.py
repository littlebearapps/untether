"""Tests for verbose progress mode rendering."""

from __future__ import annotations

from typing import Any, Literal

import pytest

import pytest

from untether.markdown import (
    HARD_BREAK,
    MAX_BODY_CHARS,
    MarkdownFormatter,
    format_verbose_detail,
)
from untether.model import Action, ActionKind
from untether.progress import ActionState, ProgressState
from untether.utils.paths import reset_run_base_dir, set_run_base_dir

# --- format_verbose_detail tests ---


@pytest.mark.parametrize("verbosity", ["compact", "verbose"])
@pytest.mark.parametrize("age_s", [5.0, 75.0])
def test_1835_a_plan_row_never_quotes_the_raw_request(
    verbosity: Literal["compact", "verbose"], age_s: float
) -> None:
    """The request can carry the previous plan (#793), and on a plan card the
    row would be the only plan text on screen."""

    def row(name: str) -> str:
        action = Action(
            id="t",
            kind="tool",
            title=name,
            detail={"name": name, "input": {"plan": "Create alpha.txt"}},
        )
        state = ProgressState(
            engine="claude",
            action_count=1,
            actions=(
                ActionState(
                    action=action,
                    phase="started",
                    ok=None,
                    display_phase="started",
                    completed=False,
                    first_seen=0,
                    last_update=0,
                    started_at=100.0,
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        formatter = MarkdownFormatter(verbosity=verbosity)
        parts = formatter.render_progress_parts(
            state, elapsed_s=age_s, now=100.0 + age_s
        )
        return parts.body or ""

    body = row("ExitPlanMode")
    assert "ExitPlanMode" in body and "alpha" not in body
    assert ("1m 15s" in body) is (age_s > 60)
    # Another tool's row still says what it works on.
    assert ("alpha" in row("Other")) is (age_s > 60 or verbosity == "verbose")


class TestFormatVerboseDetail:
    """Test format_verbose_detail for each tool type."""

    def test_bash_command(self):
        action = Action(
            id="1",
            kind="command",
            title="git status",
            detail={"name": "Bash", "input": {"command": "git diff --cached"}},
        )
        result = format_verbose_detail(action)
        assert result == "git diff --cached"

    def test_bash_command_truncated(self):
        action = Action(
            id="1",
            kind="command",
            title="long command",
            detail={"name": "Bash", "input": {"command": "x" * 300}},
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert len(result) <= 201  # 200 + ellipsis char

    def test_read_file(self):
        action = Action(
            id="1",
            kind="tool",
            title="Read",
            detail={
                "name": "Read",
                "input": {"file_path": "/home/user/project/src/settings.py"},
                "result_len": 4821,
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "settings.py" in result
        assert "4821 chars" in result

    def test_read_no_result_len(self):
        action = Action(
            id="1",
            kind="tool",
            title="Read",
            detail={
                "name": "Read",
                "input": {"file_path": "/home/user/project/README.md"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "README.md" in result
        assert "chars" not in result

    def test_edit_file(self):
        action = Action(
            id="1",
            kind="tool",
            title="Edit",
            detail={
                "name": "Edit",
                "input": {
                    "file_path": "/home/user/project/src/markdown.py",
                    "old_string": "def old_function():",
                    "new_string": "def new_function():",
                },
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "markdown.py" in result
        assert "old_function" in result

    def test_write_file(self):
        action = Action(
            id="1",
            kind="tool",
            title="Write",
            detail={
                "name": "Write",
                "input": {"file_path": "/home/user/project/new_file.py"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "new_file.py" in result

    def test_grep_pattern(self):
        action = Action(
            id="1",
            kind="tool",
            title="Grep",
            detail={
                "name": "Grep",
                "input": {"pattern": "verbose.*mode", "path": "src/"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "verbose.*mode" in result

    def test_glob_pattern(self):
        action = Action(
            id="1",
            kind="tool",
            title="Glob",
            detail={
                "name": "Glob",
                "input": {"pattern": "**/*.py"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "**/*.py" in result

    def test_task_subagent(self):
        action = Action(
            id="1",
            kind="subagent",
            title="Task",
            detail={
                "name": "Task",
                "input": {"description": "Explore codebase patterns"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "Explore codebase patterns" in result

    def test_web_search(self):
        action = Action(
            id="1",
            kind="web_search",
            title="WebSearch",
            detail={
                "name": "WebSearch",
                "input": {"query": "untether telegram verbose mode"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "untether telegram verbose mode" in result

    def test_mcp_tool(self):
        action = Action(
            id="1",
            kind="tool",
            title="brave_web_search",
            detail={
                "name": "brave_web_search",
                "server": "brave-search",
                "tool": "brave_web_search",
                "input": {"query": "test"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "brave-search:brave_web_search" in result

    def test_mcp_names_are_masked(self):
        """#1774: every tool row is masked, MCP names included."""
        key = "sk-ant-api03-" + "A" * 40
        for server, tool in ((key, "t"), ("token", key)):
            detail = {"name": tool, "server": server, "tool": tool, "input": {}}
            action = Action(id="1", kind="tool", title=tool, detail=detail)
            assert "sk-ant" not in (format_verbose_detail(action) or "")

    def test_no_detail(self):
        action = Action(id="1", kind="tool", title="unknown", detail={})
        result = format_verbose_detail(action)
        assert result is None

    def test_none_detail(self):
        action = Action(id="1", kind="tool", title="unknown", detail=None)  # type: ignore[arg-type]
        result = format_verbose_detail(action)
        assert result is None

    def test_fallback_string_arg(self):
        action = Action(
            id="1",
            kind="tool",
            title="CustomTool",
            detail={
                "name": "CustomTool",
                "input": {"some_arg": "some value"},
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert "some value" in result

    def test_empty_command(self):
        """Bash action with empty command returns None."""
        action = Action(
            id="1",
            kind="command",
            title="",
            detail={"name": "Bash", "input": {"command": ""}},
        )
        result = format_verbose_detail(action)
        assert result is None


# --- MarkdownFormatter verbose mode tests ---


def _make_action_state(
    action_id: str,
    kind: ActionKind = "tool",
    title: str = "Read",
    phase: str = "completed",
    ok: bool = True,
    detail: dict[str, Any] | None = None,
) -> ActionState:
    action = Action(id=action_id, kind=kind, title=title, detail=detail or {})
    return ActionState(
        action=action,
        phase=phase,
        ok=ok,
        display_phase=phase,
        completed=phase == "completed",
        first_seen=0,
        last_update=0,
    )


def _rows(formatter: MarkdownFormatter, state: ProgressState) -> list[str]:
    body, _ = formatter._format_body(state, now=None, units=MAX_BODY_CHARS)
    return body.split(HARD_BREAK) if body else []


class TestMarkdownFormatterVerbose:
    """Test MarkdownFormatter with verbose mode."""

    def test_compact_mode_no_detail(self):
        """Compact mode should not include detail lines."""
        formatter = MarkdownFormatter(verbosity="compact")
        state = ProgressState(
            engine="claude",
            action_count=1,
            actions=(
                _make_action_state(
                    "1",
                    detail={
                        "name": "Read",
                        "input": {"file_path": "/src/test.py"},
                    },
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        assert len(lines) == 1
        assert "→" not in lines[0]

    def test_verbose_mode_adds_detail(self):
        """Verbose mode should add a detail line below each action."""
        formatter = MarkdownFormatter(verbosity="verbose")
        state = ProgressState(
            engine="claude",
            action_count=1,
            actions=(
                _make_action_state(
                    "1",
                    detail={
                        "name": "Read",
                        "input": {"file_path": "/src/test.py"},
                    },
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        assert len(lines) == 2
        assert "→" in lines[1]
        assert "test.py" in lines[1]

    def test_verbose_detail_indented(self):
        """Verbose detail lines should be indented with 2 spaces."""
        formatter = MarkdownFormatter(verbosity="verbose")
        state = ProgressState(
            engine="claude",
            action_count=1,
            actions=(
                _make_action_state(
                    "1",
                    detail={
                        "name": "Grep",
                        "input": {"pattern": "verbose"},
                    },
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        assert lines[1].startswith("  ")

    @pytest.mark.parametrize(
        ("kind", "title", "detail", "extra"),
        [
            # Pi, then Claude and OpenCode: the command or path is the title.
            (
                "command",
                "ls && cat src/x.py",
                {
                    "tool_name": "bash",
                    "args": {"command": "ls && cat {base}/src/x.py"},
                },
                None,
            ),
            (
                "tool",
                "read: `src/x.py`",
                {"tool_name": "read", "args": {"path": "{base}/src/x.py"}},
                None,
            ),
            (
                "file_change",
                "src/x.py",
                {"tool_name": "write", "args": {"path": "{base}/src/x.py"}},
                None,
            ),
            (
                "command",
                "git status",
                {"name": "Bash", "input": {"command": "git status"}},
                None,
            ),
            (
                "tool",
                "read: `src/x.py`",
                {"name": "read", "input": {"file_path": "{base}/src/x.py"}},
                None,
            ),
            (  # OpenCode with a GPT model
                "file_change",
                "add x.txt",
                {
                    "name": "apply_patch",
                    "input": {
                        "patchText": "*** Begin Patch\n*** Add File: x.txt\n+one\n"
                    },
                },
                None,
            ),
            # What the title doesn't say still gets its line.
            (
                "tool",
                "mcp__trello__get_cards",
                {"tool_name": "mcp__trello__get_cards", "args": {"listId": "card"}},
                "→ card",
            ),
            (
                "tool",
                "read: `src/x.py`",
                {
                    "name": "Read",
                    "input": {"file_path": "{base}/src/x.py"},
                    "result_len": 42,
                },
                "→ src/x.py (42 chars)",
            ),
            (
                "command",
                "echo " + "a" * 60 + " THE END",
                {
                    "tool_name": "bash",
                    "args": {"command": "echo " + "a" * 60 + " THE END"},
                },
                "THE END",
            ),
        ],
    )
    def test_1814_no_detail_line_that_only_repeats_the_title(
        self, tmp_path, kind, title, detail, extra
    ):
        key = "args" if "args" in detail else "input"
        detail = detail | {
            key: {k: v.replace("{base}", str(tmp_path)) for k, v in detail[key].items()}
        }
        formatter = MarkdownFormatter(verbosity="verbose", command_width=40)
        state = ProgressState(
            engine="pi",
            action_count=1,
            actions=(_make_action_state("1", kind, title, detail=detail),),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        token = set_run_base_dir(tmp_path)
        try:
            lines = _rows(formatter, state)
        finally:
            reset_run_base_dir(token)
        assert len(lines) == (1 if extra is None else 2), lines
        assert extra is None or extra in lines[1]

    def test_verbose_no_detail_for_empty(self):
        """Actions with no extractable detail should not get detail lines."""
        formatter = MarkdownFormatter(verbosity="verbose")
        state = ProgressState(
            engine="claude",
            action_count=1,
            actions=(_make_action_state("1", detail={}),),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        assert len(lines) == 1

    def test_verbose_multiple_actions(self):
        """Multiple actions each get their own detail lines."""
        formatter = MarkdownFormatter(verbosity="verbose")
        state = ProgressState(
            engine="claude",
            action_count=2,
            actions=(
                _make_action_state(
                    "1",
                    kind="command",
                    title="git status",
                    detail={"name": "Bash", "input": {"command": "git status -s"}},
                ),
                _make_action_state(
                    "2",
                    detail={
                        "name": "Read",
                        "input": {"file_path": "/src/main.py"},
                    },
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        assert len(lines) == 4  # 2 action lines + 2 detail lines

    def test_max_actions_respected_in_verbose(self):
        """max_actions limits the number of actions shown in verbose mode."""
        formatter = MarkdownFormatter(verbosity="verbose", max_actions=1)
        state = ProgressState(
            engine="claude",
            action_count=2,
            actions=(
                _make_action_state(
                    "1",
                    detail={
                        "name": "Read",
                        "input": {"file_path": "/src/old.py"},
                    },
                ),
                _make_action_state(
                    "2",
                    detail={
                        "name": "Read",
                        "input": {"file_path": "/src/new.py"},
                    },
                ),
            ),
            resume=None,
            resume_line=None,
            context_line=None,
        )
        lines = _rows(formatter, state)
        # Only the last action (max_actions=1) with its detail
        assert len(lines) == 2
        assert "new.py" in lines[1]


# ---------------------------------------------------------------------------
# #481: new tool detail branches + long-running tail.
# ---------------------------------------------------------------------------


class TestNewToolDetails:
    """#481: BashOutput, KillShell, ScheduleWakeup, Monitor verbose details."""

    def test_bash_output_renders_last_line(self):
        action = Action(
            id="1",
            kind="tool",
            title="BashOutput",
            detail={
                "name": "BashOutput",
                "input": {"bash_id": "bash_abcdefgh"},
                "result_preview": "Build started\nDeploy Production: in_progress",
            },
        )
        result = format_verbose_detail(action)
        assert result == "→ Deploy Production: in_progress"

    def test_bash_output_truncates_long_line(self):
        long_line = "x" * 200
        action = Action(
            id="1",
            kind="tool",
            title="BashOutput",
            detail={
                "name": "BashOutput",
                "input": {"bash_id": "bash_abc"},
                "result_preview": long_line,
            },
        )
        result = format_verbose_detail(action)
        assert result is not None
        assert len(result) <= 130  # ~120 + "→ " prefix + ellipsis

    def test_bash_output_no_preview_falls_back_to_id(self):
        action = Action(
            id="1",
            kind="tool",
            title="BashOutput",
            detail={
                "name": "BashOutput",
                "input": {"bash_id": "bash_abcdefgh"},
            },
        )
        result = format_verbose_detail(action)
        assert result == "→ bash:abcdefgh"

    def test_kill_shell_shows_bash_id(self):
        action = Action(
            id="1",
            kind="tool",
            title="KillShell",
            detail={"name": "KillShell", "input": {"shell_id": "bash_abcdefgh"}},
        )
        result = format_verbose_detail(action)
        assert result == "→ kill bash:abcdefgh"

    def test_schedule_wakeup_with_countdown_and_reason(self):
        action = Action(
            id="1",
            kind="tool",
            title="ScheduleWakeup",
            detail={
                "name": "ScheduleWakeup",
                "input": {"delaySeconds": 300, "reason": "build check"},
                "countdown_s": 252.0,
            },
        )
        result = format_verbose_detail(action)
        assert result == '→ fires in 4m 12s · "build check"'

    def test_schedule_wakeup_falls_back_to_input_delay(self):
        # Heartbeat hasn't injected countdown_s yet.
        action = Action(
            id="1",
            kind="tool",
            title="ScheduleWakeup",
            detail={
                "name": "ScheduleWakeup",
                "input": {"delaySeconds": 60},
            },
        )
        result = format_verbose_detail(action)
        assert result == "→ fires in 1m 00s"

    def test_schedule_wakeup_no_reason(self):
        action = Action(
            id="1",
            kind="tool",
            title="ScheduleWakeup",
            detail={
                "name": "ScheduleWakeup",
                "input": {"delaySeconds": 30},
                "countdown_s": 30.0,
            },
        )
        result = format_verbose_detail(action)
        assert result == "→ fires in 30s"

    def test_monitor_renders_countdown(self):
        action = Action(
            id="1",
            kind="tool",
            title="Monitor",
            detail={
                "name": "Monitor",
                "input": {"timeout_ms": 600000},
                "countdown_s": 480.0,
            },
        )
        result = format_verbose_detail(action)
        assert result == "→ monitoring · 8m 00s remaining"

    def test_monitor_no_countdown_returns_none(self):
        action = Action(
            id="1",
            kind="tool",
            title="Monitor",
            detail={"name": "Monitor", "input": {"timeout_ms": 600000}},
        )
        result = format_verbose_detail(action)
        assert result is None


class TestFormatDuration:
    """#481: format_duration / format_countdown helpers."""

    def test_seconds_only(self):
        from untether.markdown import format_duration

        assert format_duration(0) == "0s"
        assert format_duration(45) == "45s"
        assert format_duration(59) == "59s"

    def test_minutes_and_seconds(self):
        from untether.markdown import format_duration

        assert format_duration(60) == "1m 00s"
        assert format_duration(227) == "3m 47s"
        assert format_duration(3600) == "60m 00s"

    def test_negative_clamps_to_zero(self):
        from untether.markdown import format_duration

        assert format_duration(-5) == "0s"

    def test_format_countdown_aliases_format_duration(self):
        from untether.markdown import format_countdown, format_duration

        assert format_countdown(120) == format_duration(120)


class TestLongRunningTail:
    """#481: format_action_line tail for non-completed actions older than 60s."""

    def _bash_action(self) -> Action:
        return Action(
            id="1",
            kind="command",
            title="npm run build",
            detail={"name": "Bash", "input": {"command": "npm run build"}},
        )

    def test_short_action_no_tail(self):
        from untether.markdown import format_action_line

        line = format_action_line(
            self._bash_action(),
            phase="started",
            ok=None,
            command_width=300,
            elapsed_seconds=15.0,
        )
        # No tail for actions <60s old.
        assert "·" not in line

    def test_long_running_compact_adds_tail(self):
        from untether.markdown import format_action_line

        line = format_action_line(
            self._bash_action(),
            phase="started",
            ok=None,
            command_width=300,
            elapsed_seconds=227.0,
        )
        assert "3m 47s" in line
        # #986: the title already shows the command, so the tail doesn't
        # repeat it.
        assert line.count("npm run build") == 1
        assert line.endswith(" · 3m 47s")

    def test_long_running_no_detail_shows_only_elapsed(self):
        from untether.markdown import format_action_line

        action = Action(id="1", kind="tool", title="UnknownTool", detail={})
        line = format_action_line(
            action,
            phase="started",
            ok=None,
            command_width=300,
            elapsed_seconds=120.0,
        )
        assert "2m 00s" in line

    def test_986_file_change_tail_does_not_repeat_path(self):
        from untether.markdown import format_action_line
        from untether.runners.claude import _tool_action
        from untether.schemas import claude as claude_schema

        for tool in ("Write", "Edit"):
            action = _tool_action(
                claude_schema.StreamToolUseBlock(
                    id="t1",
                    name=tool,
                    input={
                        "file_path": "/tmp/it0360-919b.txt",
                        "content": "x",
                        "old_string": "a",
                        "new_string": "b",
                    },
                ),
                parent_tool_use_id=None,
            )
            line = format_action_line(
                action,
                phase="started",
                ok=None,
                command_width=300,
                elapsed_seconds=594.0,
            )
            assert line == "▸ files: update `/tmp/it0360-919b.txt` · 9m 54s", tool

    def test_986_read_and_grep_tail_do_not_repeat_title(self):
        from untether.markdown import format_action_line
        from untether.runners.tool_actions import tool_kind_and_title

        for name, inp, needle in (
            ("Read", {"file_path": "/tmp/big.log"}, "/tmp/big.log"),
            ("Grep", {"pattern": "TODO"}, "TODO"),
            ("Task", {"description": "audit the repo"}, "audit the repo"),
        ):
            kind, title = tool_kind_and_title(name, inp, path_keys=("file_path",))
            action = Action(
                id="1", kind=kind, title=title, detail={"name": name, "input": inp}
            )
            line = format_action_line(
                action,
                phase="started",
                ok=None,
                command_width=300,
                elapsed_seconds=120.0,
            )
            assert line.count(needle) == 1, line
            assert line.endswith(" · 2m 00s"), line

    def test_986_tail_keeps_detail_the_title_lacks(self):
        from untether.markdown import format_action_line

        action = Action(
            id="1",
            kind="tool",
            title="BashOutput",
            detail={
                "name": "BashOutput",
                "input": {"bash_id": "abc12345"},
                "result_preview": "step 1\nDeploy Production: in_progress",
            },
        )
        line = format_action_line(
            action,
            phase="started",
            ok=None,
            command_width=300,
            elapsed_seconds=120.0,
        )
        assert line == "▸ tool: BashOutput · 2m 00s · Deploy Production: in_progress"

    def test_986_truncated_command_title_keeps_tail_detail(self):
        from untether.markdown import format_action_line

        cmd = "npm run build -- --verbose --watch=false"
        action = Action(
            id="1",
            kind="command",
            title=cmd,
            detail={"name": "Bash", "input": {"command": cmd}},
        )
        line = format_action_line(
            action,
            phase="started",
            ok=None,
            command_width=12,
            elapsed_seconds=120.0,
        )
        # The title is cut to 12 chars, so the tail still shows the command.
        assert line.endswith(f" · 2m 00s · `{cmd}`"), line

    def test_completed_action_no_tail(self):
        from untether.markdown import format_action_line

        line = format_action_line(
            self._bash_action(),
            phase="completed",
            ok=True,
            command_width=300,
            elapsed_seconds=300.0,
        )
        # Tail is for in-progress actions only — completed lines are
        # already terminal and don't need an elapsed counter.
        assert "5m" not in line

    def test_no_elapsed_no_tail(self):
        from untether.markdown import format_action_line

        line = format_action_line(
            self._bash_action(),
            phase="started",
            ok=None,
            command_width=300,
            elapsed_seconds=None,
        )
        assert "·" not in line
