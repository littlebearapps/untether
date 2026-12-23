"""#512: OpenCode's model list (``opencode models``) and the `/config` picker."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from untether.context import RunContext
from untether.runners import opencode as oc
from untether.runners.opencode import OpenCodeRunner
from untether.telegram import engine_overrides
from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
from untether.telegram.commands.config import _STALE_TOAST, ConfigCommand
from untether.telegram.engine_overrides import EngineOverrides

pytestmark = pytest.mark.anyio

CHAT = 123
LIST = "deepseek/chat\nopenai/gpt-5.4\nopenai/gpt-5.4-fast\n"


class _Cli:
    """A fake ``opencode`` that prints ``output`` and records each spawn."""

    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "opencode"
        self.output = tmp_path / "models.txt"
        self.spawns = tmp_path / "spawns.txt"
        self.set(LIST)
        self.runner = OpenCodeRunner(opencode_cmd=str(self.path))

    def set(self, output: str, *, tail: str = "") -> None:
        self.output.write_text(output, encoding="utf-8")
        self.path.write_text(
            "#!/bin/sh\n"
            f'echo "$* | $PWD" >> "{self.spawns}"\n'
            "echo '[plugin] loading some/thing' >&2\n"
            f'cat "{self.output}"\n{tail}\n'
        )
        self.path.chmod(0o755)

    def calls(self) -> list[str]:
        return self.spawns.read_text().splitlines() if self.spawns.exists() else []


@pytest.fixture
def cli(tmp_path: Path) -> _Cli:
    return _Cli(tmp_path)


# --- reading the list ----------------------------------------------------------


def test_parse_keeps_only_usable_ids() -> None:
    output = (
        "openai/gpt-5.4\r\n"
        "\n"
        "openrouter/anthropic/claude-sonnet:free\n"
        "openai/gpt-5.4\n"  # repeated
        "Loading plugins from a/b\n"  # spaces
        "\x1b[32mopenai/green\x1b[0m\n"
        "-openai/flag\n"
        "openai/gpt\u202eevil\n"  # would display reversed
        "openai/bad\ufffd\n"
        "no-slash\n/name\nprovider/\n"
        f"openai/{'x' * 300}\n"
    )
    assert oc.parse_opencode_models(output) == (
        "openai/gpt-5.4",
        "openrouter/anthropic/claude-sonnet:free",
    )


async def test_read_runs_like_a_run_and_is_cached_per_folder(
    cli: _Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    models = await oc.read_opencode_models(cli.runner, folder)
    assert models is not None
    assert models.ids == tuple(LIST.split())
    assert await oc.read_opencode_models(cli.runner, folder) is models
    assert len(cli.calls()) == 1
    assert cli.calls() == [f"models | {folder}"]
    await oc.read_opencode_models(cli.runner, tmp_path)
    assert len(cli.calls()) == 2
    # A quick second Refresh reuses the list; a later one asks again.
    assert await oc.read_opencode_models(cli.runner, folder, refresh=True) is models
    assert len(cli.calls()) == 2
    monkeypatch.setattr(oc, "_MODELS_REFRESH_GAP_S", 0.0)
    await oc.read_opencode_models(cli.runner, folder, refresh=True)
    assert len(cli.calls()) == 3


async def test_read_uses_the_runners_filtered_env(
    cli: _Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    real = oc.manage_subprocess

    def _spy(cmd: Any, **kwargs: Any) -> Any:
        seen.update(kwargs, cmd=cmd)
        return real(cmd, **kwargs)

    monkeypatch.setattr(oc, "manage_subprocess", _spy)
    monkeypatch.setenv("MY_APP_PASSWORD", "fake-canary")
    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "fake-canary")
    assert await oc.read_opencode_models(cli.runner, None) is not None
    assert seen["cmd"] == [str(cli.path), "models"]
    assert "PATH" in seen["env"]
    assert "fake-canary" not in seen["env"].values()


async def test_parallel_taps_share_one_spawn(cli: _Cli) -> None:
    async with anyio.create_task_group() as tg:
        for refresh in (True, True, False):
            tg.start_soon(
                lambda r=refresh: oc.read_opencode_models(cli.runner, None, refresh=r)
            )
    assert len(cli.calls()) == 1


@pytest.mark.parametrize("kind", ["exit", "empty", "timeout", "too_large", "missing"])
async def test_failures_give_no_list_and_are_not_hammered(
    cli: _Cli, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    runner = cli.runner
    if kind == "exit":
        cli.set(LIST, tail="exit 3")
    elif kind == "empty":
        cli.set("nothing here\n")
    elif kind == "timeout":
        monkeypatch.setattr(oc, "_MODELS_TIMEOUT_S", 0.3)
        cli.set(LIST, tail="exec sleep 30")
    elif kind == "too_large":
        monkeypatch.setattr(oc, "_MODELS_MAX_BYTES", 10)
    else:
        runner = OpenCodeRunner(opencode_cmd=str(cli.path.with_name("nope")))
    with anyio.fail_after(15):
        assert await oc.read_opencode_models(runner, None) is None
        spawned = len(cli.calls())
        assert await oc.read_opencode_models(runner, None) is None
    assert len(cli.calls()) == spawned
    assert oc.peek_opencode_models(runner, None) is None


async def test_unsupported_cli_and_full_host_never_spawn(
    cli: _Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oc, "_probe_opencode_version", lambda path: "2.0.23")
    assert await oc.read_opencode_models(cli.runner, None) is None
    monkeypatch.setattr(oc, "_probe_opencode_version", lambda path: "1.19.6")
    monkeypatch.setattr(
        OpenCodeRunner, "_check_prespawn_ram_guard", lambda self, resume: object()
    )
    oc._VERSION_CACHE.clear()
    assert await oc.read_opencode_models(cli.runner, None, refresh=True) is None
    assert cli.calls() == []


# --- the picker ----------------------------------------------------------------


class _Chat:
    """One chat's `/config`, driven by callback data."""

    def __init__(self, cli: _Cli, tmp_path: Path) -> None:
        self.cli = cli
        self.config_path = tmp_path / "untether.toml"
        self.engine = "opencode"
        self.folder: Path | None = tmp_path
        self.prefs = ChatPrefsStore(resolve_prefs_path(self.config_path))
        self.taps = 0
        self.edits: list[Any] = []

    async def tap(self, args: str) -> str | None:
        """Tap ``config:<args>``; returns the late toast. Edits are kept."""
        self.taps += 1
        ctx = MagicMock()
        ctx.args_text = args
        ctx.text = f"config:{args}"
        ctx.callback_query_id = f"cb-{self.taps}"
        ctx.message.channel_id = CHAT
        ctx.config_path = self.config_path
        ctx.ambient_context = RunContext(project="proj")
        ctx.runtime.default_engine = self.engine
        ctx.runtime.available_engine_ids.return_value = ("opencode", "codex")
        ctx.runtime.engine_availability_notes.return_value = ()
        ctx.runtime.default_context_for_chat.return_value = None
        ctx.runtime.project_default_engine.return_value = None
        ctx.runtime.resolve_run_cwd.return_value = self.folder
        ctx.runtime.resolve_runner.return_value = SimpleNamespace(
            runner=self.cli.runner
        )
        ctx.executor = AsyncMock()
        await ConfigCommand().handle(ctx)
        self.edits = [call.args[1] for call in ctx.executor.edit.call_args_list]
        return ConfigCommand.pop_late_toast(ctx.callback_query_id)

    @property
    def text(self) -> str:
        return self.edits[-1].text

    @property
    def rows(self) -> list[list[tuple[str, str]]]:
        keyboard = self.edits[-1].extra["reply_markup"]["inline_keyboard"]
        return [[(b["text"], b["callback_data"]) for b in row] for row in keyboard]

    def data(self, label: str) -> str:
        """The callback args of the button that reads *label*."""
        found = [d for row in self.rows for text, d in row if text == label]
        assert len(found) == 1, (label, self.rows)
        return found[0].removeprefix("config:")

    async def model(self) -> str | None:
        override = await self.prefs.get_engine_override(CHAT, "opencode")
        return override.model if override else None


@pytest.fixture
def chat(cli: _Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Chat:
    monkeypatch.setattr(engine_overrides, "get_engine_default_model", lambda _: None)
    return _Chat(cli, tmp_path)


async def test_button_is_on_the_engine_page_for_opencode_only(chat: _Chat) -> None:
    await chat.tap("ag")
    assert chat.data("Choose model") == "md:v0"
    assert "Tap <b>Choose model</b>, or use <code>/model set" in chat.text
    assert chat.cli.calls() == []  # opening the page spawns nothing
    chat.engine = "codex"
    await chat.tap("ag")
    assert "Choose model" not in str(chat.rows) + chat.text
    await chat.tap("md:v0")
    assert "Engine & model" in chat.text
    assert chat.cli.calls() == []


async def test_pick_a_model(chat: _Chat) -> None:
    await chat.prefs.set_engine_override(
        CHAT, "opencode", EngineOverrides(reasoning="high", show_api_cost=False)
    )
    assert await chat.tap("md:v0") is None
    assert "Asking OpenCode" in chat.edits[0].text
    # no Back while it loads: the list would replace the page Back opened
    assert chat.edits[0].extra["reply_markup"]["inline_keyboard"] == []
    assert "Model: <b>default</b>" in chat.text
    assert chat.rows == [
        [("deepseek (1)", "config:md:v0.0"), ("openai (2)", "config:md:v1.0")],
        [("↻ Refresh", "config:md:re"), ("← Back", "config:ag")],
    ]
    await chat.tap(chat.data("openai (2)"))
    assert len(chat.edits) == 1  # cached: no "asking" step
    assert [row[0][0] for row in chat.rows[:2]] == ["gpt-5.4", "gpt-5.4-fast"]
    assert chat.data("← Back") == "md:v0"

    toast = await chat.tap(chat.data("gpt-5.4-fast"))
    assert toast == "Model: openai/gpt-5.4-fast"
    assert "Model: <b>openai/gpt-5.4-fast</b>" in chat.text
    override = await chat.prefs.get_engine_override(CHAT, "opencode")
    assert override == EngineOverrides(
        model="openai/gpt-5.4-fast", reasoning="high", show_api_cost=False
    )
    await chat.tap("md:v0")
    chat.data("✓ openai (2)")
    await chat.tap("md:v1.0")
    chat.data("✓ gpt-5.4-fast")
    assert len(chat.cli.calls()) == 1

    assert await chat.tap("md:clr") == "Model: cleared"
    assert await chat.model() is None


async def test_with_no_override_opencodes_own_default_is_ticked(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        engine_overrides, "get_engine_default_model", lambda _: "openai/gpt-5.4"
    )
    await chat.tap("md:v0")
    assert "Model: <b>openai/gpt-5.4</b>" in chat.text
    await chat.tap(chat.data("✓ openai (2)"))
    chat.data("✓ gpt-5.4")


async def test_one_provider_skips_the_provider_list_and_pages(chat: _Chat) -> None:
    chat.cli.set("".join(f"openai/m{n}\n" for n in range(23)))
    await chat.tap("md:v0")
    assert "Page 1 of 3" in chat.text
    assert [row[0][0] for row in chat.rows[:10]] == [f"m{n}" for n in range(10)]
    assert chat.rows[10] == [("Next ›", "config:md:v0.1")]
    assert chat.data("← Back") == "ag"
    await chat.tap("md:v0.1")
    assert [text for text, _ in chat.rows[10]] == ["‹ Prev", "Next ›"]
    await chat.tap("md:v0.99")  # an old button, past the end
    assert "Page 3 of 3" in chat.text
    assert await chat.tap(chat.data("m22")) == "Model: openai/m22"


async def test_many_providers_are_paged_within_telegrams_limits(chat: _Chat) -> None:
    names = "".join(f"p{n}/{'x' * 240}{m}\n" for n in range(45) for m in range(30))
    chat.cli.set(names)
    await chat.tap("md:v0")
    assert "Page 1 of 3" in chat.text
    await chat.tap("md:v2")
    await chat.tap(chat.data("p44 (30)"))
    await chat.tap(chat.data("Next ›"))
    buttons = [b for row in chat.rows for b in row]
    assert len(buttons) <= 100
    assert all(len(data.encode()) <= 64 for _, data in buttons)
    toast = await chat.tap(chat.data(f"{'x' * 240}15"))
    assert toast is not None and len(toast) <= 200
    assert await chat.model() == f"p44/{'x' * 240}15"


async def test_no_list_keeps_the_model_set_text(chat: _Chat) -> None:
    chat.cli.set("", tail="exit 1")
    await chat.tap("md:v0")
    assert "didn't return a model list" in chat.text
    assert "<code>/model set &lt;name&gt;</code>" in chat.text
    assert chat.rows == [[("↻ Refresh", "config:md:re"), ("← Back", "config:ag")]]
    chat.cli.set(LIST)
    await chat.tap("md:re")
    chat.data("openai (2)")


@pytest.mark.parametrize(
    "why", ["changed", "expired", "restarted", "engine", "folder", "index", "fake"]
)
async def test_a_stale_pick_changes_nothing(
    chat: _Chat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    await chat.prefs.set_engine_override(
        CHAT, "opencode", EngineOverrides(model="kept/model")
    )
    await chat.tap("md:v1.0")
    pick = chat.data("gpt-5.4-fast")
    if why == "changed":
        monkeypatch.setattr(oc, "_MODELS_REFRESH_GAP_S", 0.0)
        chat.cli.set("deepseek/chat\ndeepseek/new\n" + LIST)
        await chat.tap("md:re")
    elif why == "expired":
        monkeypatch.setattr(oc, "_MODELS_TAP_MAX_AGE_S", 0.0)
    elif why == "restarted":
        oc.reset_models_cache()
    elif why == "engine":
        chat.engine = "codex"
    elif why == "folder":
        chat.folder = tmp_path / "elsewhere"
    elif why == "index":
        pick = pick.split(".")[0] + ".99"
    else:
        pick = "md:s00000000.0"
    spawned = len(chat.cli.calls())
    assert await chat.tap(pick) == _STALE_TOAST
    assert chat.edits == []
    assert await chat.model() == "kept/model"
    assert len(chat.cli.calls()) == spawned


async def test_names_from_the_cli_are_escaped(chat: _Chat) -> None:
    chat.cli.set("<b>x&y/<i>m</i>\n")
    await chat.tap("md:v0")
    assert "Provider: <b>&lt;b&gt;x&amp;y</b>" in chat.text
    await chat.tap(chat.data("<i>m</i>"))
    assert "&lt;i&gt;m&lt;/i&gt;" in chat.text
    assert await chat.model() == "<b>x&y/<i>m</i>"
