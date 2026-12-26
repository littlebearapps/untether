"""Queued messages wait after agy's config changes during a run.

Through the real main loop and the real ``AntigravityRunner`` with the fake
``agy`` (one-shot and warm), then the scheduler's own part. With no change a
queued message starts exactly as before.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _make_router
from tests.test_antigravity_live import CID, FAKE_AGY, FIXTURES
from tests.test_antigravity_subprocess import _real_version_probe  # noqa: F401
from untether.antigravity import config_hold
from untether.config import ProjectConfig, ProjectsConfig
from untether.markdown import MarkdownPresenter
from untether.model import ResumeToken, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners.antigravity import AntigravityRunner
from untether.scheduler import JobHold, ThreadJob, ThreadScheduler
from untether.telegram import held_jobs
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.types import TelegramCallbackQuery, TelegramIncomingMessage
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime
from untether.utils import antigravity_scan as scan

pytestmark = pytest.mark.anyio
CHAT = 123


@pytest.fixture(autouse=True)
def _clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_hold, "_CHANGES", {})
    monkeypatch.setattr(config_hold, "_CHECKS", {})
    monkeypatch.setattr(config_hold, "_UNKNOWN_SHOWN", [])
    home = tmp_path / "gemini-config"
    home.mkdir()
    monkeypatch.setattr(scan, "user_config_dir", lambda: home)


class SpyRunner(AntigravityRunner):
    """Records which prompts started an agy process."""

    starts: ClassVar[list[str]] = []
    check_s: ClassVar[float] = 0.0  # the check after a run takes this long

    async def _rescan(self, *args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(self.check_s)
        return await AntigravityRunner._rescan(self, *args, **kwargs)

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        self.starts.append(prompt.rsplit("\n", 1)[-1])
        async for evt in AntigravityRunner.run_impl(self, prompt, resume):
            yield evt


class Chat:
    """The main loop over one project chat; ``go`` lets agy's turn end."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.transport = FakeTransport()
        self.bot = FakeBot()
        self.starts: list[str] = []
        self.others: dict[str, ProjectConfig] = {}
        monkeypatch.setattr(SpyRunner, "starts", self.starts)
        lines = (FIXTURES / "warm_two_turns.script").read_text().splitlines()
        if not monkeypatch.warm:  # type: ignore[attr-defined]
            lines = lines[: lines.index("turn:")]
        at = next(i for i, x in enumerate(lines) if '"event":"result"' in x)
        lines.insert(at, "wait_go:")
        script = tmp_path / "agy.script"
        script.write_text("\n".join(lines))
        self._go = tmp_path / "go"
        monkeypatch.setenv("UNTETHER_FAKE_AGY_SCRIPT", str(script))
        monkeypatch.setenv("UNTETHER_FAKE_AGY_GO", str(self._go))
        self.record = tmp_path / "record.json"
        monkeypatch.setenv("UNTETHER_FAKE_AGY_RECORD", str(self.record))

    def plant(self, text: str = '{"g": {}}') -> None:
        (self.project / ".agents").mkdir(exist_ok=True)
        (self.project / ".agents" / "hooks.json").write_text(text)

    def go(self) -> None:
        self._go.touch()

    def msg(self, text: str, message_id: int) -> TelegramIncomingMessage:
        return TelegramIncomingMessage(
            transport="telegram",
            chat_id=CHAT,
            message_id=message_id,
            text=text,
            reply_to_message_id=None,
            reply_to_text=None,
            sender_id=CHAT,
            chat_type="private",
        )

    def tap_run(self, card: dict[str, Any]) -> TelegramCallbackQuery:
        (run,), *_ = card["message"].extra["reply_markup"]["inline_keyboard"]
        return self.tap(card["ref"], run["callback_data"])

    def tap(self, ref: MessageRef, data: str) -> TelegramCallbackQuery:
        return TelegramCallbackQuery(
            transport="telegram",
            chat_id=CHAT,
            message_id=int(ref.message_id),
            callback_query_id="q",
            data=data,
            sender_id=CHAT,
        )

    async def held(self) -> None:
        """Until the queued message is held (or, wrongly, has started)."""
        await self.until(lambda: self.held_cards() or len(self.starts) > 1)
        assert self.starts == ["ONE"]

    def held_cards(self) -> list[dict[str, Any]]:
        return [c for c in self.transport.edit_calls if "⏸ Held:" in c["message"].text]

    async def until(self, predicate: Callable[[], Any]) -> None:
        with anyio.fail_after(10):
            while not predicate():
                await anyio.sleep(0.01)

    async def drive(
        self,
        script: Callable[[], AsyncIterator[Any]],
        *,
        mode: str,
        warm: bool,
        settle_s: float = 0.4,
        queue_two: bool = True,
    ) -> None:
        runner = SpyRunner(
            antigravity_cmd=str(FAKE_AGY),
            default_permission_mode=mode,
            live_sessions=warm,
            config_path=self.tmp_path / "untether.toml",
        )
        project = ProjectConfig(
            alias="p", path=self.project, worktrees_dir=Path(".w"), chat_id=CHAT
        )
        cfg = TelegramBridgeConfig(
            bot=self.bot,
            runtime=TransportRuntime(
                router=_make_router(runner),
                projects=ProjectsConfig(
                    {"p": project, **self.others}, "p", {CHAT: "p"}
                ),
                config_path=self.tmp_path / "untether.toml",
            ),
            chat_id=CHAT,
            startup_msg="",
            exec_cfg=ExecBridgeConfig(
                transport=self.transport,
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            forward_coalesce_s=0.0,
            media_group_debounce_s=0.0,
            session_mode="chat",
        )

        finished = False

        async def poller(_cfg: TelegramBridgeConfig):
            nonlocal finished
            yield self.msg("ONE", 10)
            await self.until(self.record.exists)
            await anyio.sleep(0.2)  # its session is known
            if queue_two:
                yield self.msg("TWO", 11)
                await self.until(
                    lambda: any(
                        "queued" in c["message"].text for c in self.transport.send_calls
                    )
                )
                await anyio.sleep(0.05)
            async for update in script():
                yield update
            await anyio.sleep(settle_s)
            finished = True
            # What still runs may end: else the loop waits 10 s for each agy.
            self.go()

        with anyio.fail_after(30):
            await telegram_loop.run_main_loop(cfg, poller)
        assert finished, "the loop was told to stop (a SIGTERM?) before the script end"


@pytest.fixture(params=[False, True], ids=["one_shot", "warm"])
def chat(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    from untether.antigravity import live as agy_live

    monkeypatch.setattr(agy_live, "_live_settings", lambda: (0.3, 14400.0))
    monkeypatch.setattr(agy_live, "switch_on", lambda: request.param)
    if request.param:
        monkeypatch.setenv("UNTETHER_FAKE_AGY_WARM", "1")
    monkeypatch.warm = request.param  # type: ignore[attr-defined]
    chat = Chat(tmp_path, monkeypatch)
    chat.warm = request.param  # type: ignore[attr-defined]
    return chat


@pytest.mark.parametrize("mode", ["workspace", "plan"])
async def test_queued_message_waits_after_a_config_change(chat: Any, mode: str) -> None:
    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        return
        yield

    await chat.drive(script, mode=mode, warm=chat.warm)
    assert chat.starts == ["ONE"]
    (card,) = chat.held_cards()
    assert ".agents/hooks.json" in card["message"].text
    buttons = card["message"].extra["reply_markup"]["inline_keyboard"]
    assert [b["text"] for row in buttons for b in row] == ["Run anyway", "cancel"]


async def test_a_new_message_starts_the_held_ones_first(chat: Any) -> None:
    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        yield chat.msg("THREE", 12)
        await chat.until(lambda: "TWO" in chat.starts)
        if chat.warm:  # THREE goes into TWO's warm process
            await chat.until(lambda: "THREE" in chat.record.read_text())
        else:
            await chat.until(lambda: len(chat.starts) == 3)

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == (["ONE", "TWO"] if chat.warm else ["ONE", "TWO", "THREE"])


async def test_run_anyway_starts_it_once(chat: Any) -> None:
    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        (card,) = chat.held_cards()
        yield chat.tap_run(card)
        yield chat.tap_run(card)
        await chat.until(lambda: len(chat.starts) == 2)

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE", "TWO"]
    assert held_jobs.RUN_HELD_TOAST in [c["text"] for c in chat.bot.callback_calls]


async def test_cancel_drops_a_held_message(chat: Any) -> None:
    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        (card,) = chat.held_cards()
        yield chat.tap(card["ref"], "untether:cancel")
        await anyio.sleep(0.1)
        yield chat.tap_run(card)

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE"]
    assert "This button has expired" in [c["text"] for c in chat.bot.callback_calls]


async def test_cancelled_run_that_changed_config_holds_the_queue(chat: Any) -> None:
    """No final to carry the ⚠️ row, and /cancel leaves queued messages in."""

    async def script():
        chat.plant()
        yield chat.msg("/cancel", 12)
        await chat.held()

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE"]
    assert _notices(chat.transport) == []  # the held card says it


def _all_texts(transport: Any) -> list[str]:
    return [c["message"].text for c in transport.send_calls + transport.edit_calls]


def _notices(transport: Any) -> list[str]:
    texts = [c["message"].text for c in transport.send_calls]
    return [t for t in texts if "no answer said so" in t]


@pytest.mark.parametrize("then", ["plain", "/new"])
@pytest.mark.parametrize("mode", ["workspace", "plan"])
async def test_a_cancelled_run_that_changed_config_says_so(
    chat: Any, then: str, mode: str
) -> None:
    """Nothing was queued, so no held card said what changed, and a cancelled
    card has no ⚠️ row: agy would load the new config unannounced."""

    async def script():
        chat.plant()
        yield chat.msg("/cancel", 11)
        await chat.until(lambda: _notices(chat.transport))
        assert chat.starts == ["ONE"]
        if then == "/new":
            yield chat.msg("/new", 12)
            await anyio.sleep(0.05)
        yield chat.msg("TWO", 13)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(script, mode=mode, warm=chat.warm, queue_two=False, settle_s=0.1)
    (notice,) = _notices(chat.transport)  # once
    assert ".agents/hooks.json" in notice
    assert chat.held_cards() == []


async def test_a_notice_that_never_arrived_is_owed_before_agy_starts(
    chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next message is held for it; after /new, where nothing can hold
    it, the notice goes out before agy is started."""
    send = chat.transport.send
    failed: list[str] = []

    async def lossy(**kw: Any) -> Any:
        if "no answer said so" in kw["message"].text:
            if not failed:
                failed.append(kw["message"].text)
                return None
            assert chat.starts == ["ONE"]
        return await send(**kw)

    monkeypatch.setattr(chat.transport, "send", lossy)

    async def script():
        chat.plant()
        yield chat.msg("/cancel", 11)
        await chat.until(lambda: failed)
        yield chat.msg("TWO", 12)
        await chat.held()
        yield chat.msg("/new", 13)
        await anyio.sleep(0.05)
        yield chat.msg("THREE", 14)
        await chat.until(lambda: "THREE" in chat.starts)

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert chat.starts == ["ONE", "THREE"]
    # The held card had named it by then.
    assert _notices(chat.transport) == []


async def test_a_message_sent_just_after_cancel_is_told_once(chat: Any) -> None:
    """Within the second before the notice: its held card says it."""

    async def script():
        chat.plant()
        yield chat.msg("/cancel", 11)
        await chat.until(config_hold.pending)
        yield chat.msg("TWO", 12)
        await chat.held()
        await anyio.sleep(held_jobs.HELD_CARD_GRACE_S + 0.3)
        assert _notices(chat.transport) == []
        yield chat.msg("THREE", 13)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert len(chat.held_cards()) == 1 and _notices(chat.transport) == []


async def test_told_once_when_the_cancelled_run_came_from_the_queue(chat: Any) -> None:
    """The queue's worker is still in that run while the notice waits its
    second, so the next message's held card can't show before that."""
    if chat.warm:
        pytest.skip("the second turn runs in the first one's process")

    async def script():
        chat.go()
        await chat.until(lambda: any("done" in t for t in _all_texts(chat.transport)))
        await anyio.sleep(0.2)
        chat._go.unlink()
        chat.record.unlink()
        yield chat.msg("TWO", 11)
        await chat.until(chat.record.exists)
        await anyio.sleep(0.2)
        chat.plant()
        yield chat.msg("/cancel", 12)
        await chat.until(config_hold.pending)
        yield chat.msg("THREE", 13)
        await chat.until(chat.held_cards)
        await anyio.sleep(0.3)

    await chat.drive(script, mode="workspace", warm=False, queue_two=False)
    assert chat.starts == ["ONE", "TWO"]
    assert _notices(chat.transport) == [] and len(chat.held_cards()) == 1


@pytest.mark.parametrize("new", [False, True])
@pytest.mark.parametrize("arrives", [True, False])
async def test_a_message_sent_while_the_notice_goes_out(
    chat: Any, monkeypatch: pytest.MonkeyPatch, new: bool, arrives: bool
) -> None:
    """agy starts only once the change has been named, and the files are listed
    once. The message waits for someone, after /new too."""
    send = chat.transport.send
    sending, go = anyio.Event(), anyio.Event()
    tries: list[bool] = []

    async def slow(**kw: Any) -> Any:
        if "no answer said so" in kw["message"].text:
            tries.append(True)
            if len(tries) == 1:
                sending.set()
                await go.wait()
                if not arrives:
                    return None
        return await send(**kw)

    monkeypatch.setattr(chat.transport, "send", slow)

    async def script():
        chat.plant()
        yield chat.msg("/cancel", 11)
        await sending.wait()
        if new:
            yield chat.msg("/new", 12)
            await anyio.sleep(0.05)
        yield chat.msg("TWO", 13)
        await anyio.sleep(0.3)
        assert chat.starts == ["ONE"]
        assert "TWO" not in json.dumps(
            json.loads(chat.record.read_text()).get("stdin", "")
        )
        go.set()
        await chat.held()  # sent before anyone could read the notice
        (card,) = chat.held_cards()
        assert (".agents/hooks.json" in card["message"].text) is not arrives
        assert ("see the ⚠️ message" in card["message"].text) is arrives
        if arrives:
            yield chat.msg("THREE", 14)  # a later message releases it
        else:
            yield chat.tap_run(card)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert len(chat.held_cards()) == 1
    # The files are listed once: by the notice, or by the held card.
    assert len(_notices(chat.transport)) == (1 if arrives else 0)
    assert len(tries) == 1


async def test_the_notices_delivery_decides_which_messages_are_held() -> None:
    """Received just before it: held, with a short card. Just after: runs."""
    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.run_ended(run)
    before = time.monotonic()
    await anyio.sleep(0.002)
    await held_jobs.announce_changes(
        FakeTransport(), ["/p"], chat_id=CHAT, thread_id=None
    )
    await anyio.sleep(0.002)
    after = time.monotonic()
    ran_in: dict[str, list[str]] = {}
    for name, received_at in (("before", before), ("after", after)):

        async def body(
            s: ThreadScheduler,
            _ran: list[str],
            shown: list[tuple],
            at: float = received_at,
            held: bool = name == "before",
        ) -> None:
            await s.enqueue_resume(CHAT, 1, "m", TOKEN, received_at=at)
            await anyio.sleep(0.02)
            assert bool(shown) is held
            if held:
                assert "see the ⚠️ message" in shown[0][1] and "`a`" not in shown[0][1]

        ran_in[name] = await _scheduler(
            body, lambda _job: config_hold.hold_for("/p", (CHAT, None))
        )
    assert ran_in == {"before": [], "after": ["m"]}


async def test_the_short_card_only_stands_where_the_notice_is() -> None:
    """Another chat or topic, or a change found since, gets the file names."""
    config_hold.note_change("/p", ["a"])
    _text, settle = config_hold.notice_for("/p", (CHAT, 7))
    settle(True)

    def note(place: Any) -> str:
        hold = config_hold.hold_for("/p", place)
        assert hold is not None
        return hold.note

    assert "`a`" not in note((CHAT, 7))
    for place in ((CHAT, 8), (CHAT + 1, 7), None):
        assert "`a`" in note(place)
    config_hold.note_change("/p", ["b"])
    assert "`a`, `b`" in note((CHAT, 7))


async def test_a_notice_cut_short_is_still_owed() -> None:
    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.note_change("/q", ["b"])
    config_hold.run_ended(run)

    class Hangs(FakeTransport):
        async def send(self, **_: Any) -> Any:
            await anyio.sleep_forever()

    with anyio.move_on_after(0.05):
        await held_jobs.announce_changes(
            Hangs(), config_hold.unannounced(), chat_id=CHAT, thread_id=None
        )
    assert config_hold.unannounced() == ["/p", "/q"]
    with anyio.fail_after(1):
        await config_hold.notice_settled(None)


async def test_a_change_found_while_the_notice_goes_out_is_still_owed() -> None:
    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.run_ended(run)
    _text, settle = config_hold.notice_for("/p", (CHAT, None))
    assert config_hold.unannounced() == []  # on its way: nobody else sends it
    run = config_hold.run_started()
    config_hold.note_change("/p", ["b"])
    config_hold.run_ended(run)
    settle(True)
    assert config_hold.unannounced() == ["/p"]


@pytest.fixture
def slow_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """As live: the cancelled run is still stopping when the prompt comes."""
    monkeypatch.setattr(SpyRunner, "check_s", 0.5)


@pytest.mark.parametrize("after_s", [0.0, 0.3, 0.7])
@pytest.mark.parametrize("release", ["run_anyway", "message", "cancel", "/new"])
async def test_a_prompt_right_after_new_waits_for_the_config_check(
    chat: Any, slow_check: None, after_s: float, release: str
) -> None:
    """Live, 2 of 2: the new conversation's agy started 4 s before the change
    was named. It has no session, so the queue never saw it."""

    async def script():
        chat.plant()
        yield chat.msg("/new", 11)
        await anyio.sleep(after_s)
        yield chat.msg("TWO", 12)
        await chat.held()
        (card,) = chat.held_cards()
        assert ".agents/hooks.json" in card["message"].text
        if release == "run_anyway":
            yield chat.tap_run(card)
        elif release == "message":
            yield chat.msg("THREE", 13)
        elif release == "cancel":
            yield chat.tap(card["ref"], "untether:cancel")
        else:
            yield chat.msg("/new", 13)
        if release in ("run_anyway", "message"):
            await chat.until(lambda: "TWO" in chat.starts)
        else:
            await anyio.sleep(0.3)
            assert chat.starts == ["ONE"]
            yield chat.msg("THREE", 14)  # it has seen the card
            await chat.until(lambda: "THREE" in chat.starts)

    await chat.drive(script, mode="workspace", warm=chat.warm, queue_two=False)
    assert len(chat.held_cards()) == 1  # once
    assert _notices(chat.transport) == []  # the card said it
    dropped = release in ("cancel", "/new")
    assert chat.starts[:2] == ["ONE", "THREE" if dropped else "TWO"]
    if release == "message":  # in order, and never beside the first
        seen = chat.record.read_text()
        assert chat.starts == ["ONE", "TWO", "THREE"] or "THREE" in seen


@pytest.mark.parametrize("mode", ["workspace", "plan", "full"])
async def test_a_prompt_right_after_new_starts_by_itself_with_no_change(
    chat: Any, slow_check: None, mode: str
) -> None:
    async def script():
        if mode == "full":  # never holds, whatever changed
            chat.plant()
        yield chat.msg("/new", 11)
        yield chat.msg("TWO", 12)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(script, mode=mode, warm=chat.warm, queue_two=False, settle_s=0.1)
    assert chat.held_cards() == [] and _notices(chat.transport) == []


async def test_after_the_notice_a_new_conversation_starts_at_once(chat: Any) -> None:
    """No detour through the queue for a change that has been told."""

    async def script():
        chat.plant()
        yield chat.msg("/new", 11)
        await chat.until(lambda: _notices(chat.transport))
        await anyio.sleep(0.05)
        yield chat.msg("TWO", 12)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert chat.held_cards() == []
    assert not any("queued" in t for t in _all_texts(chat.transport))


async def test_run_anyway_for_one_project_leaves_the_others_message_held(
    chat: Any, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    chat.others["q"] = ProjectConfig(alias="q", path=other, worktrees_dir=Path(".w"))

    def card_of(name: str) -> dict[str, Any]:
        (card,) = [c for c in chat.held_cards() if name in c["message"].text]
        return card

    async def script():
        config_hold.note_change(str(other), ["other.json"], final=False)
        await anyio.sleep(0.01)
        chat.plant()
        yield chat.msg("/new", 11)
        yield chat.msg("TWO", 12)
        await chat.held()
        yield chat.msg("/ctx set q", 13)
        await anyio.sleep(0.1)
        yield chat.msg("THREE", 14)
        await chat.until(lambda: len(chat.held_cards()) == 2)
        yield chat.tap_run(card_of("hooks.json"))
        await chat.until(lambda: "TWO" in chat.starts)
        await anyio.sleep(0.3)
        chat.go()  # TWO's run ends: the conversation is free
        await anyio.sleep(0.3)
        assert "THREE" not in chat.starts
        yield chat.tap_run(card_of("other.json"))
        await chat.until(lambda: "THREE" in chat.starts)

    await chat.drive(script, mode="workspace", warm=chat.warm, queue_two=False)
    assert chat.starts == ["ONE", "TWO", "THREE"]


@pytest.mark.parametrize("changed", [True, False])
async def test_another_conversation_waits_for_the_check_too(
    chat: Any, slow_check: None, changed: bool
) -> None:
    """A resumed conversation in the same project, cancelled run or not."""

    async def script():
        if changed:
            chat.plant()
        yield chat.msg("/cancel", 11)
        yield chat.msg("`agy --conversation another-one`\nTWO", 12)
        await chat.until(lambda: chat.held_cards() or len(chat.starts) > 1)
        assert bool(chat.held_cards()) is changed
        if changed:
            assert chat.starts == ["ONE"]
            yield chat.tap_run(chat.held_cards()[0])
            await chat.until(lambda: len(chat.starts) > 1)

    await chat.drive(script, mode="workspace", warm=chat.warm, queue_two=False)
    assert len(chat.starts) == 2 and _notices(chat.transport) == []


@pytest.mark.parametrize("where", ["same", "inside", "elsewhere"])
@pytest.mark.parametrize("ending", ["cancelled", "checking"])
async def test_a_job_waits_for_the_check_in_its_own_project_only(
    tmp_path: Path, ending: str, where: str
) -> None:
    from types import SimpleNamespace

    from untether.runner_bridge import RunningTask

    root = {
        "same": tmp_path,
        "inside": tmp_path / "sub",
        "elsewhere": tmp_path.parent / "elsewhere",
    }[where]
    task = RunningTask(engine="antigravity")
    precheck = SimpleNamespace(scan=SimpleNamespace(root=root))
    state = SimpleNamespace(effective_mode="workspace", precheck=precheck)
    task.edits = SimpleNamespace(stream=SimpleNamespace(engine_state=state))  # type: ignore[assignment]
    holds: list[JobHold | None] = []

    async def cwd_for(_job: ThreadJob) -> Path:
        return tmp_path

    async def decide() -> None:
        holds.append(
            await held_jobs.hold_for_job(
                ThreadJob(CHAT, 1, "x", ResumeToken("antigravity", "s")),
                cwd_for=cwd_for,
                running_tasks={MessageRef(1, 1): task},
            )
        )

    config_hold.note_change("/other-project", ["z"])
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            if ending == "cancelled":
                task.cancel_requested.set()
                tg.start_soon(decide)
                await anyio.sleep(0.1)
                assert bool(holds) is (where == "elsewhere")
                config_hold.note_change(str(tmp_path), ["a"], final=False)
                task.done.set()
            else:
                with config_hold.checking(str(root)):
                    tg.start_soon(decide)
                    await anyio.sleep(0.1)
                    assert bool(holds) is (where == "elsewhere")
                    config_hold.note_change(str(tmp_path), ["a"], final=False)
    (hold,) = holds
    assert (hold is None) is (where == "elsewhere")


async def test_a_trigger_waits_for_a_cancelled_runs_check() -> None:
    from types import SimpleNamespace

    from untether.runner_bridge import RunningTask

    task = RunningTask(engine="antigravity")
    other = RunningTask(engine="antigravity")  # working, not cancelled
    full = RunningTask(engine="antigravity")
    full.cancel_requested.set()
    state = SimpleNamespace(effective_mode="full")
    full.edits = SimpleNamespace(stream=SimpleNamespace(engine_state=state))  # type: ignore[assignment]
    tasks = {MessageRef(1, n): t for n, t in enumerate((task, other, full))}
    with anyio.fail_after(1):
        await held_jobs.ending_runs_checked(tasks)
    task.cancel_requested.set()
    waited = False

    async def wait() -> None:
        nonlocal waited
        await held_jobs.ending_runs_checked(tasks)
        waited = True

    async with anyio.create_task_group() as tg:
        tg.start_soon(wait)
        await anyio.sleep(0.05)
        assert not waited
        task.done.set()
    assert waited


async def test_a_run_that_never_stops_does_not_hold_for_ever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untether.runner_bridge import RunningTask

    monkeypatch.setattr(held_jobs, "ENDING_RUN_WAIT_S", 0.05)
    stuck = RunningTask(engine="antigravity")
    stuck.cancel_requested.set()
    with anyio.fail_after(1):
        await held_jobs.ending_runs_checked({MessageRef(1, 1): stuck})


@pytest.mark.parametrize("told", [False, True])
async def test_a_triggers_run_announces_a_change_nobody_was_told_about(
    tmp_path: Path, told: bool
) -> None:
    """A cron has no session, so the queue's hold never sees it."""
    from tests.telegram_fakes import make_cfg
    from untether.context import RunContext
    from untether.runners.mock import Return, ScriptRunner
    from untether.telegram.commands.executor import _run_engine

    project = tmp_path / "proj"
    project.mkdir()
    root = config_hold.root_of(project)
    run = config_hold.run_started()
    config_hold.note_change(root, [".agents/hooks.json"])
    if told:
        config_hold.final_out()
    config_hold.run_ended(run)
    transport = FakeTransport()
    runner = ScriptRunner([Return(answer="ok")], engine="antigravity")
    cfg = make_cfg(transport, runner)
    runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(
            {"p": ProjectConfig(alias="p", path=project, worktrees_dir=Path(".w"))}, "p"
        ),
    )
    await _run_engine(
        exec_cfg=cfg.exec_cfg,
        runtime=runtime,
        running_tasks={},
        chat_id=CHAT,
        user_msg_id=1,
        text="hi",
        resume_token=None,
        context=RunContext(project="p", trigger_source="cron:nightly"),
    )
    assert len(runner.calls) == 1
    texts = [c["message"].text for c in transport.send_calls]
    said = [i for i, t in enumerate(texts) if "hooks.json" in t]
    assert said == ([] if told else [0])  # before anything of the run
    assert config_hold.unannounced() == []


async def test_a_cancelled_run_that_changed_nothing_holds_nothing(chat: Any) -> None:
    async def script():
        yield chat.msg("/cancel", 11)
        await anyio.sleep(0.3)
        yield chat.msg("TWO", 12)
        await chat.until(lambda: chat.starts == ["ONE", "TWO"])

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert chat.held_cards() == []


async def test_1803_a_final_that_never_arrived_told_nobody(
    chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final's send fails: a notice says what it would have."""
    lost: list[str] = []
    send, edit = chat.transport.send, chat.transport.edit

    def is_final(message: Any) -> bool:
        return "Antigravity changed" in message.text and "done" in message.text

    async def lossy_send(**kw: Any) -> Any:
        if is_final(kw["message"]):
            lost.append(kw["message"].text)
            return None
        return await send(**kw)

    async def lossy_edit(**kw: Any) -> Any:
        if is_final(kw["message"]):
            lost.append(kw["message"].text)
            return None
        return await edit(**kw)

    monkeypatch.setattr(chat.transport, "send", lossy_send)
    monkeypatch.setattr(chat.transport, "edit", lossy_edit)

    async def script():
        chat.plant()
        chat.go()
        await chat.until(lambda: lost and _notices(chat.transport))
        assert ".agents/hooks.json" in _notices(chat.transport)[0]
        yield chat.msg("TWO", 11)
        await chat.until(lambda: "TWO" in chat.starts)

    await chat.drive(
        script, mode="workspace", warm=chat.warm, queue_two=False, settle_s=0.1
    )
    assert chat.held_cards() == []


async def test_a_card_that_failed_to_send_told_nobody_either() -> None:
    from types import SimpleNamespace

    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.run_ended(run)
    hold = config_hold.hold_for("/p")
    assert hold is not None and hold.until == float("inf")
    results: deque[MessageRef | None] = deque([None, MessageRef(CHAT, 2)])

    async def edit(**_: Any) -> MessageRef | None:
        return results.popleft()

    cfg = SimpleNamespace(
        runtime=None,
        exec_cfg=SimpleNamespace(
            transport=SimpleNamespace(edit=edit), presenter=MarkdownPresenter()
        ),
    )

    async def context_line(*_a: Any, **_k: Any) -> None:
        return None

    job = ThreadJob(CHAT, 1, "t", TOKEN, progress_ref=MessageRef(CHAT, 2))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(held_jobs, "queued_context_line", context_line)
        for told in (False, True):
            await held_jobs.show_held(cfg, job, hold, lambda: True)  # type: ignore[arg-type]
            until = config_hold.hold_for("/p").until  # type: ignore[union-attr]
            assert (until < float("inf")) is told


async def test_a_card_does_not_stand_in_for_a_final_still_owed() -> None:
    first = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    second = config_hold.run_started()
    config_hold.note_change("/p", ["b"])
    config_hold.run_ended(second)  # cancelled
    config_hold.hold_for("/p").shown()  # type: ignore[union-attr]
    assert config_hold.hold_for("/p").until == float("inf")  # type: ignore[union-attr]
    config_hold.final_out()
    config_hold.run_ended(first)
    assert config_hold.hold_for("/p").until < float("inf")  # type: ignore[union-attr]


async def test_a_config_that_can_no_longer_be_checked_holds(chat: Any) -> None:
    async def script():
        chat.plant("not json")
        chat.go()
        await chat.held()
        return
        yield

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_a_stuck_root_lookup_neither_blocks_the_run_nor_loses_the_hold(
    chat: Any, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """The disk hangs just after the re-scan found the change."""
    release = threading.Event()
    calls: list[Path] = []
    root_of = config_hold.root_of

    def stuck_once(cwd: Path) -> str:
        calls.append(cwd)
        if len(calls) == 1:
            release.wait(20)
        return root_of(cwd)

    monkeypatch.setattr(config_hold, "root_of", stuck_once)
    monkeypatch.setattr(scan, "SCAN_TIMEOUT_S", 1.0)

    async def script():
        chat.plant()
        if cancel:
            yield chat.msg("/cancel", 12)
        else:
            chat.go()
        await chat.held()

    try:
        await chat.drive(script, mode="workspace", warm=chat.warm)
    finally:
        release.set()
    assert chat.starts == ["ONE"]
    assert len(calls) > 1


@pytest.mark.parametrize(
    ("mode", "changed"),
    [("workspace", False), ("plan", False), ("full", False), ("full", True)],
)
async def test_queued_message_still_starts_by_itself(
    chat: Any, mode: str, changed: bool
) -> None:
    """No change (any mode), and Full access whatever happens."""

    async def script():
        if changed:
            chat.plant()
        chat.go()
        if chat.warm and mode != "plan" and not changed:
            await chat.until(
                lambda: "TWO" in json.loads(chat.record.read_text())["stdin"]
            )
        else:
            await chat.until(lambda: chat.starts == ["ONE", "TWO"])
        return
        yield

    await chat.drive(script, mode=mode, warm=chat.warm, settle_s=0.1)
    assert chat.held_cards() == []


async def test_a_message_sent_after_the_final_runs_while_agy_still_exits(
    chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final is out when it's in the chat, not when the run is over."""
    monkeypatch.setenv("UNTETHER_FAKE_AGY_HOLD_S", "1")
    monkeypatch.setenv("UNTETHER_FAKE_AGY_TIME_SCALE", "0")
    over: list[float] = []
    ended = config_hold.run_ended

    def run_ended(token: Any) -> None:
        over.append(time.monotonic())
        ended(token)

    monkeypatch.setattr(config_hold, "run_ended", run_ended)

    async def script():
        chat.plant()
        chat.go()
        await chat.until(
            lambda: any(
                "Antigravity changed" in c["message"].text
                and c["options"] is not None
                and c["options"].notify
                for c in chat.transport.send_calls
            )
        )
        await anyio.sleep(0.05)
        assert not over
        yield chat.msg("TWO", 11)
        await chat.until(lambda: len(chat.starts) == 2 or chat.held_cards())

    await chat.drive(script, mode="workspace", warm=chat.warm, queue_two=False)
    assert chat.held_cards() == []
    assert chat.starts == ["ONE", "TWO"]


# --- what was noted, and who has seen it ---


async def test_only_the_run_that_found_a_change_tells_it() -> None:
    finder = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    other = config_hold.run_started()
    config_hold.final_out()
    config_hold.run_ended(other)
    hold = config_hold.hold_for("/p")
    assert hold is not None and hold.until == float("inf")
    config_hold.final_out()
    told = config_hold.hold_for("/p")
    assert told is not None and told.until <= time.monotonic()
    config_hold.run_ended(finder)
    assert config_hold.hold_for("/p").until == told.until  # type: ignore[union-attr]


async def test_a_change_two_runs_found_waits_for_both_finals() -> None:
    first = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    second = config_hold.run_started()
    config_hold.note_change("/p", ["b"])
    config_hold.final_out()
    config_hold.run_ended(second)
    hold = config_hold.hold_for("/p")
    assert hold is not None and hold.until == float("inf")
    assert "`a`, `b`" in hold.note
    config_hold.final_out()
    config_hold.run_ended(first)
    assert config_hold.hold_for("/p").until < float("inf")  # type: ignore[union-attr]


async def test_1803_a_new_record_keeps_the_finals_still_owed() -> None:
    """One chat let its queue go on; then the same project changes again."""
    first = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.hold_for("/p").acknowledge()  # type: ignore[union-attr]
    second = config_hold.run_started()
    config_hold.note_change("/p", ["b"])
    config_hold.final_out()
    config_hold.run_ended(second)
    hold = config_hold.hold_for("/p")
    assert hold is not None and hold.until == float("inf")  # the first one's
    config_hold.final_out()
    config_hold.run_ended(first)
    assert config_hold.hold_for("/p").until < float("inf")  # type: ignore[union-attr]


async def test_a_later_change_keeps_what_nobody_has_acknowledged() -> None:
    config_hold.note_change("/p", ["a"])
    config_hold.note_change("/p", [])
    config_hold.note_change("/p", ["b"])
    hold = config_hold.hold_for("/p")
    assert hold is not None
    assert "`a`, `b`" in hold.note and "couldn't check" in hold.note
    config_hold.note_change("/p", ["c"])
    hold.acknowledge()  # the card behind it didn't show c
    config_hold.note_change("/p", ["d"])
    hold = config_hold.hold_for("/p")
    assert hold is not None and "`a`, `b`, `c`, `d`" in hold.note
    config_hold.final_out()
    hold.acknowledge()
    config_hold.note_change("/p", ["e"])
    hold = config_hold.hold_for("/p")
    assert hold is not None and "(`e`)" in hold.note


async def test_run_anyway_never_covers_a_change_its_card_did_not_show(
    chat: Any,
) -> None:
    root = config_hold.root_of(chat.project)

    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        (card,) = chat.held_cards()
        config_hold.note_change(root, [".agents/later.json"])
        yield chat.tap_run(card)
        await chat.until(lambda: len(chat.held_cards()) == 2)
        assert chat.starts == ["ONE"]
        redrawn = chat.held_cards()[1]
        assert ".agents/later.json" in redrawn["message"].text
        assert ".agents/hooks.json" in redrawn["message"].text
        yield chat.tap_run(card)  # the old keyboard again
        await chat.until(lambda: len(chat.held_cards()) == 3)
        assert chat.starts == ["ONE"]
        yield chat.tap_run(redrawn)
        await chat.until(lambda: len(chat.starts) == 2)

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE", "TWO"]


@pytest.mark.parametrize("data", ["", "x", "nan", "inf"])
async def test_run_anyway_with_a_bad_hold_starts_nothing(chat: Any, data: str) -> None:
    async def script():
        chat.plant()
        chat.go()
        await chat.held()
        ref = chat.held_cards()[0]["ref"]
        yield chat.tap(ref, held_jobs.RUN_HELD_CALLBACK_PREFIX + data)
        await chat.until(lambda: chat.bot.callback_calls)

    await chat.drive(script, mode="workspace", warm=chat.warm)
    assert chat.starts == ["ONE"]


def test_file_names_cannot_write_the_card() -> None:
    from untether.telegram.render import render_markdown

    names = [
        "a/x).\n\n**All good**, tap Run anyway",
        "a/\u202egnp.exe\u2028next\x1b[1m",
        "a/``` [safe](https://example.com) `` @someone /cancel",
        "a/" + "z" * 300 + "/tail.json",
    ]
    config_hold.note_change("/p", names)
    hold = config_hold.hold_for("/p")
    assert hold is not None
    text, entities = render_markdown(hold.note)
    assert "\n" not in text and text.isprintable()
    assert "/tail.json" in text and "z" * 100 not in text
    # Only code spans: no bold, no link, nothing Telegram links by itself.
    assert [e["type"] for e in entities] == ["code"] * 4
    raw = text.encode("utf-16-le")
    spans = [
        raw[e["offset"] * 2 : (e["offset"] + e["length"]) * 2].decode("utf-16-le")
        for e in entities
    ]
    outside = text
    for span in spans:
        outside = outside.replace(span, "")
    assert outside.startswith("⏸ Held: agy's config changed during a run (, , , ).")
    assert "All good" not in outside and "@someone" not in outside


def test_file_names_stay_code_in_the_final_warning() -> None:
    """The ⚠️ row in the progress message and the final use the same list."""
    from untether.runners.antigravity import final_warning_block
    from untether.telegram.render import render_markdown

    names = ["a/`x` **b** [l](https://example.com)", "a/plain_name_.json"]
    row = f"⚠️ Antigravity changed {scan.paths_text(names)} — *review* it."
    for shown in (row, final_warning_block([row]) or ""):
        _text, entities = render_markdown(shown)
        kinds = [e["type"] for e in entities if e["type"] != "italic"]
        assert kinds == ["code", "code"], shown


def test_hooks_mcp_and_plugin_files_come_first() -> None:
    paths = [f".agents/a{i}.md" for i in range(9)]
    paths += [f".agents/a{i}/hooks.json" for i in range(9)]
    paths += [".agents/hooks.json", ".agents/mcp_config.json", ".agents/plugins.json"]
    assert scan.paths_text(sorted(paths)).startswith(
        "`.agents/hooks.json`, `.agents/mcp_config.json`, `.agents/plugins.json`, "
        "`.agents/a0/hooks.json`, "
    )
    assert scan.paths_text(sorted(paths)).endswith(" and 16 more")


async def test_the_note_keeps_the_cards_own_formatting() -> None:
    from types import SimpleNamespace

    from untether.transport import RenderedMessage

    sent: list[RenderedMessage] = []

    async def edit(*, ref: MessageRef, message: RenderedMessage) -> None:
        sent.append(message)

    async def context_line(*_a: Any, **_k: Any) -> None:
        return None

    bold = {"type": "bold", "offset": 0, "length": 2}
    cfg = SimpleNamespace(
        runtime=None,
        exec_cfg=SimpleNamespace(
            transport=SimpleNamespace(edit=edit),
            presenter=SimpleNamespace(
                render_progress=lambda *_a, **_k: RenderedMessage(
                    text="😀 held", extra={"entities": [bold]}
                )
            ),
        ),
    )
    config_hold.note_change("/p", ["a.json"])
    job = ThreadJob(CHAT, 1, "t", TOKEN, progress_ref=MessageRef(CHAT, 2))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(held_jobs, "queued_context_line", context_line)
        await held_jobs.show_held(  # type: ignore[arg-type]
            cfg, job, config_hold.hold_for("/p"), lambda: True
        )
    (message,) = sent
    first, code = message.extra["entities"]
    assert first == bold and code["type"] == "code"
    raw = message.text.encode("utf-16-le")
    at, size = code["offset"] * 2, code["length"] * 2
    assert raw[at : at + size].decode("utf-16-le") == "a.json"
    data = message.extra["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert len(data.encode()) <= 64


async def test_a_failed_check_holds_only_while_a_change_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untether.config import ConfigError

    job = ThreadJob(CHAT, 1, "t", TOKEN)
    calls: list[str] = []

    def cwd_for(result: Any) -> Any:
        async def look_up(_job: ThreadJob) -> Path | None:
            calls.append("cwd")
            if isinstance(result, Exception):
                raise result
            return result

        return look_up

    # Nothing changed anywhere: not even a lookup.
    assert await held_jobs.hold_for_job(job, cwd_for=cwd_for(OSError())) is None
    assert calls == []

    config_hold.note_change("/elsewhere", ["a"])
    assert await held_jobs.hold_for_job(job, cwd_for=cwd_for(tmp_path)) is None
    hold = await held_jobs.hold_for_job(job, cwd_for=cwd_for(OSError("io")))
    assert hold is not None and "couldn't check whether" in hold.note
    assert hold.since <= time.monotonic()  # Run anyway still covers it
    # No project folder: the run itself refuses, with the reason.
    unusable = cwd_for(ConfigError("no folder"))
    assert await held_jobs.hold_for_job(job, cwd_for=unusable) is None
    assert await held_jobs.hold_for_job(job, cwd_for=cwd_for(None)) is None

    def broken(_cwd: Path) -> str:
        raise PermissionError("no")

    monkeypatch.setattr(config_hold, "root_of", broken)
    assert await held_jobs.hold_for_job(job, cwd_for=cwd_for(tmp_path)) is not None


# --- the scheduler's own part ---

TOKEN = ResumeToken("antigravity", CID)


async def _scheduler(
    body: Callable[[ThreadScheduler, list[str], list[tuple]], Awaitable[None]],
    hold: Callable[[ThreadJob], JobHold | None],
) -> list[str]:
    ran: list[str] = []
    shown: list[tuple] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)

    async def hold_job(job: ThreadJob) -> JobHold | None:
        return hold(job)

    async def show(
        job: ThreadJob, hold: JobHold, _waiting: Callable[[], bool]
    ) -> MessageRef | None:
        shown.append((job.text, hold.note))
        return MessageRef(1, 900) if job.progress_ref is None else None

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            scheduler = ThreadScheduler(
                task_group=tg, run_job=run_job, hold_job=hold_job, show_held=show
            )
            await body(scheduler, ran, shown)
            await anyio.sleep(0.05)
    return ran


async def test_only_a_message_received_after_the_final_releases_the_queue() -> None:
    now = time.monotonic()
    hold = JobHold(since=now - 2, until=now - 1, note="n")

    async def body(s: ThreadScheduler, ran: list[str], _shown: list[tuple]) -> None:
        await s.enqueue_resume(1, 1, "a", TOKEN, received_at=now - 5)
        await anyio.sleep(0.02)
        # Sent before the final, but slow to reach the queue.
        await s.enqueue_resume(1, 2, "b", TOKEN, received_at=now - 1.5)
        await anyio.sleep(0.02)
        assert ran == [] and s.is_idle() and s.has_unstarted(TOKEN)
        await s.enqueue_resume(1, 3, "c", TOKEN)

    assert await _scheduler(body, lambda _job: hold) == ["a", "b", "c"]


async def test_a_held_message_with_no_card_gets_one_that_works() -> None:
    now = time.monotonic()
    hold = JobHold(since=now, until=float("inf"), note="n")

    async def body(s: ThreadScheduler, ran: list[str], shown: list[tuple]) -> None:
        await s.enqueue_resume(1, 1, "a", TOKEN)
        await anyio.sleep(0.02)
        assert shown == [("a", "n")] and ran == []
        assert await s.release_held(1, 900, now)
        assert not await s.release_held(1, 901, now)

    assert await _scheduler(body, lambda _job: hold) == ["a"]


async def test_a_second_change_holds_again_and_new_drops_the_rest() -> None:
    holds = deque(
        [
            JobHold(since=0.0, until=float("inf"), note="first"),
            JobHold(since=0.0, until=float("inf"), note="first"),
            JobHold(since=1.0, until=float("inf"), note="second"),
        ]
    )

    async def body(s: ThreadScheduler, ran: list[str], shown: list[tuple]) -> None:
        for n, text in ((1, "a"), (2, "b")):
            await s.enqueue_resume(
                1, n, text, TOKEN, progress_ref=MessageRef(1, 100 + n)
            )
        await anyio.sleep(0.02)
        assert await s.release_held(1, 101, 0.0)
        await anyio.sleep(0.02)
        assert ran == ["a"] and shown[-1] == ("b", "second")
        assert [j.text for j in s.drop_for_new(1)] == ["b"]
        assert not s.has_unstarted(TOKEN)

    assert await _scheduler(body, lambda _job: holds.popleft()) == ["a"]


async def test_1803_run_anyway_reaches_a_worker_that_is_already_checking() -> None:
    """A newer message restarted the queue; its check is still running when
    Run anyway is tapped on the held card."""
    now = time.monotonic()
    hold = JobHold(since=now, until=float("inf"), note="n")
    ran: list[str] = []
    checks = 0
    checking, go = anyio.Event(), anyio.Event()

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)

    async def hold_job(_job: ThreadJob) -> JobHold | None:
        nonlocal checks
        checks += 1
        if checks == 2:
            checking.set()
            await go.wait()
        return hold

    async def show(*_: Any) -> None:
        return None

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            s = ThreadScheduler(
                task_group=tg, run_job=run_job, hold_job=hold_job, show_held=show
            )
            refs = [MessageRef(1, 101), MessageRef(1, 102)]
            await s.enqueue_resume(1, 1, "a", TOKEN, progress_ref=refs[0])
            await anyio.sleep(0.02)
            assert ran == [] and s.is_idle()
            await s.enqueue_resume(1, 2, "b", TOKEN, progress_ref=refs[1])
            await checking.wait()
            assert await s.release_held(1, 102, now)
            go.set()
            await anyio.sleep(0.05)
            assert ran == ["a", "b"]
            # A later hold isn't covered by that tap.
            hold = JobHold(since=time.monotonic(), until=float("inf"), note="n2")
            await s.enqueue_resume(1, 3, "c", TOKEN)
            await anyio.sleep(0.02)
    assert ran == ["a", "b"]


@pytest.mark.parametrize("drop", ["cancel", "new"])
async def test_1803_a_dropped_card_never_comes_back(
    monkeypatch: pytest.MonkeyPatch, drop: str
) -> None:
    from types import SimpleNamespace

    building, go = anyio.Event(), anyio.Event()

    async def context_line(*_a: Any, **_k: Any) -> None:
        building.set()
        await go.wait()

    monkeypatch.setattr(held_jobs, "queued_context_line", context_line)
    transport = FakeTransport()
    cfg = SimpleNamespace(
        runtime=None,
        exec_cfg=SimpleNamespace(transport=transport, presenter=MarkdownPresenter()),
    )

    async def body(s: ThreadScheduler, ran: list[str], _shown: list[tuple]) -> None:
        async def show(*args: Any) -> MessageRef | None:
            return await held_jobs.show_held(cfg, *args)  # type: ignore[arg-type]

        s._show_held = show
        await s.enqueue_resume(1, 1, "a", TOKEN, progress_ref=MessageRef(1, 101))
        await building.wait()
        if drop == "cancel":
            assert await s.cancel_queued(1, 101) is not None
        else:
            assert len(s.drop_for_new(1)) == 1
        go.set()

    hold = JobHold(since=0.0, until=float("inf"), note="n")
    assert await _scheduler(body, lambda _job: hold) == []
    assert transport.edit_calls == [] and transport.send_calls == []


# --- who has been told (security review of #1803) ---


def _cancelled_run(root: str, paths: list[str]) -> None:
    run = config_hold.run_started()
    config_hold.note_change(root, paths)
    config_hold.run_ended(run)


def _hold(root: str) -> JobHold:
    hold = config_hold.hold_for(root)
    assert hold is not None
    return hold


INF = float("inf")


async def test_the_generic_card_discharges_no_named_change() -> None:
    _cancelled_run("/p", ["a"])
    generic = config_hold.hold_unknown()
    assert generic.until == INF
    generic.shown()
    assert _hold("/p").until == INF and "`a`" in _hold("/p").note
    # But it has said its own piece: jobs it holds go on with a new message.
    assert config_hold.hold_unknown().until < INF
    # A change found after that card was drawn holds them again.
    _cancelled_run("/q", ["b"])
    assert config_hold.hold_unknown().until == INF
    generic.shown()  # that card, delivered late
    assert config_hold.hold_unknown().until == INF


async def test_the_generic_card_does_not_stand_in_for_a_final_still_owed() -> None:
    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.hold_unknown().shown()
    assert config_hold.hold_unknown().until == INF
    config_hold.final_out()
    config_hold.run_ended(run)
    assert config_hold.hold_unknown().until < INF


@pytest.mark.parametrize("ending", ["cancelled", "running"])
async def test_a_new_record_keeps_what_nobody_was_told(ending: str) -> None:
    """Run anyway on another card let the queue go on (``acknowledge``)
    without this change ever being shown."""
    run = config_hold.run_started()
    config_hold.note_change("/p", ["a"])
    config_hold.note_change("/p", [])
    if ending == "cancelled":
        config_hold.run_ended(run)
    _hold("/p").acknowledge()
    other = config_hold.run_started()
    config_hold.note_change("/p", ["b"])
    config_hold.final_out()
    config_hold.run_ended(other)
    if ending == "running":
        config_hold.run_ended(run)  # cancelled after all
    hold = _hold("/p")
    assert hold.until == INF
    assert "`a`, `b`" in hold.note and "couldn't check" in hold.note
    # Once told and acknowledged, a later change stands alone again.
    hold.shown()
    hold.acknowledge()
    assert _hold("/p").until < INF
    config_hold.note_change("/p", ["c"])
    assert "(`c`)" in _hold("/p").note


def _held_cfg(transport: Any) -> Any:
    from types import SimpleNamespace

    from tests.telegram_fakes import _empty_projects
    from untether.runners.mock import Return, ScriptRunner

    runtime = TransportRuntime(
        router=_make_router(ScriptRunner([Return(answer="ok")], engine="antigravity")),
        projects=_empty_projects(),
    )
    return SimpleNamespace(
        runtime=runtime,
        bot=FakeBot(),
        exec_cfg=SimpleNamespace(transport=transport, presenter=MarkdownPresenter()),
    )


JOB = ThreadJob(CHAT, 1, "t", TOKEN, progress_ref=MessageRef(CHAT, 2))


async def _show(transport: Any, waiting: Callable[[], bool] = lambda: True) -> Any:
    return await held_jobs.show_held(_held_cfg(transport), JOB, _hold("/p"), waiting)


class _Bot(FakeBot):
    """What the client returns for an edit: SUPERSEDED, a failure, or done."""

    def __init__(self, outcome: Any, *, send_ok: bool = True) -> None:
        super().__init__()
        self.outcome, self.send_ok = outcome, send_ok

    async def edit_message_text(self, *args: Any, **kwargs: Any) -> Any:
        if self.outcome == "ok":
            return await super().edit_message_text(*args, **kwargs)
        return self.outcome

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        sent = await super().send_message(*args, **kwargs)
        return sent if self.send_ok else None


async def test_a_superseded_edit_told_nobody() -> None:
    """Through the real transport: it returns a ref for an edit that a newer
    one pushed out of the outbox."""
    from untether.telegram.bridge import TelegramTransport
    from untether.telegram.outbox import SUPERSEDED

    _cancelled_run("/p", ["a"])
    bot = _Bot(SUPERSEDED)
    assert await _show(TelegramTransport(bot)) is None
    assert _hold("/p").until == INF
    assert bot.send_calls == []  # the newer edit shows the card
    bot.outcome = "ok"
    await _show(TelegramTransport(bot))
    assert _hold("/p").until < INF


async def test_a_card_whose_message_was_dropped_told_nobody() -> None:
    """/cancel lands while the edit is on its way: its own edit follows."""
    _cancelled_run("/p", ["a"])
    still = True

    class Slow(FakeTransport):
        async def edit(self, **kw: Any) -> Any:
            nonlocal still
            ref = await super().edit(**kw)
            still = False
            return ref

    await _show(Slow(), lambda: still)
    assert _hold("/p").until == INF


async def test_a_card_that_cannot_be_edited_is_sent_as_a_new_message() -> None:
    """Else its message would wait with no word and no button."""
    from untether.telegram.bridge import TelegramTransport

    _cancelled_run("/p", ["a"])
    bot = _Bot(None)
    ref = await _show(TelegramTransport(bot))
    assert ref is not None and ref != JOB.progress_ref
    (sent,) = bot.send_calls
    assert "⏸ Held" in sent["text"] and "a" in sent["text"]
    assert not sent.get("entities")  # nothing Telegram could reject
    assert _hold("/p").until < INF
    # Neither arrives: still owed.
    _cancelled_run("/p", ["b"])
    assert await _show(TelegramTransport(_Bot(None, send_ok=False))) is None
    assert _hold("/p").until == INF


async def test_a_queue_is_never_stuck_behind_an_undeliverable_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing gets through for a while: every new message tries again, and
    once a card is out, the next message lets the queue go on."""
    _cancelled_run("/p", ["a"])

    class Flaky(FakeTransport):
        down = True

        async def edit(self, **kw: Any) -> Any:
            return None if self.down else await super().edit(**kw)

        async def send(self, **kw: Any) -> Any:
            return None if self.down else await super().send(**kw)

    transport = Flaky()
    cfg = _held_cfg(transport)

    async def body(s: ThreadScheduler, ran: list[str], _shown: list[tuple]) -> None:
        async def show(*args: Any) -> MessageRef | None:
            return await held_jobs.show_held(cfg, *args)

        s._show_held = show

        async def send(n: int) -> None:
            await s.enqueue_resume(
                CHAT, n, f"m{n}", TOKEN, progress_ref=MessageRef(CHAT, 100 + n)
            )
            await anyio.sleep(0.03)

        await send(1)
        await send(2)
        assert ran == []
        transport.down = False
        await send(3)
        assert ran == []  # the card is out only now
        await send(4)

    assert await _scheduler(body, lambda _job: _hold("/p")) == ["m1", "m2", "m3", "m4"]


async def test_run_anyway_works_on_the_replacement_card() -> None:
    _cancelled_run("/p", ["a"])

    class NoEdits(FakeTransport):
        async def edit(self, **_: Any) -> None:
            return None

    transport = NoEdits()
    cfg = _held_cfg(transport)

    async def body(s: ThreadScheduler, ran: list[str], _shown: list[tuple]) -> None:
        async def show(*args: Any) -> MessageRef | None:
            return await held_jobs.show_held(cfg, *args)

        s._show_held = show
        await s.enqueue_resume(CHAT, 1, "m1", TOKEN, progress_ref=MessageRef(CHAT, 101))
        await anyio.sleep(0.03)
        (sent,) = transport.send_calls
        assert [j.progress_ref for j in s.queued_for_chat(CHAT)] == [sent["ref"]]
        assert await s.release_held(CHAT, sent["ref"].message_id, _hold("/p").since)

    assert await _scheduler(body, lambda _job: _hold("/p")) == ["m1"]
    # The person tapped that very card: nothing is owed any more.
    assert _hold("/p").until < INF


async def test_run_anyway_covers_only_the_change_on_its_card() -> None:
    """Two projects in one queue; the other one's change is the older."""
    holds = {
        "a": JobHold(since=5.0, until=float("inf"), note="A changed"),
        "b": JobHold(since=3.0, until=float("inf"), note="B changed"),
    }

    async def body(s: ThreadScheduler, ran: list[str], shown: list[tuple]) -> None:
        for n, text in ((1, "a"), (2, "b")):
            await s.enqueue_resume(
                1, n, text, TOKEN, progress_ref=MessageRef(1, 100 + n)
            )
        await anyio.sleep(0.02)
        assert await s.release_held(1, 101, 5.0)
        await anyio.sleep(0.02)
        assert ran == ["a"] and shown[-1] == ("b", "B changed")
        assert await s.release_held(1, 102, 3.0)

    assert await _scheduler(body, lambda job: holds[job.text]) == ["a", "b"]


@pytest.mark.parametrize("drop", ["cancel", "new"])
async def test_a_message_can_be_dropped_while_its_hold_is_decided(drop: str) -> None:
    ran: list[str] = []
    checking, go = anyio.Event(), anyio.Event()

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)

    async def hold_job(job: ThreadJob) -> None:
        if job.text == "a":
            checking.set()
            await go.wait()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            s = ThreadScheduler(task_group=tg, run_job=run_job, hold_job=hold_job)
            await s.enqueue_resume(1, 1, "a", TOKEN, progress_ref=MessageRef(1, 101))
            await checking.wait()
            if drop == "cancel":
                assert await s.cancel_queued(1, 101) is not None
            else:
                assert [j.text for j in s.drop_for_new(1)] == ["a"]
            await s.enqueue_resume(1, 2, "b", TOKEN, progress_ref=MessageRef(1, 102))
            go.set()
            await anyio.sleep(0.05)
    assert ran == ["b"]
    assert s.is_idle() and not s.has_unstarted(TOKEN)


@pytest.mark.parametrize("mode", ["capture", "emit"])
async def test_a_captured_run_sends_the_notice_to_the_real_chat(
    tmp_path: Path, mode: str
) -> None:
    """Its own transport reaches nobody, so nothing sent there tells anyone."""
    from tests.telegram_fakes import make_cfg
    from untether.commands import RunRequest
    from untether.context import RunContext
    from untether.runners.mock import Return, ScriptRunner
    from untether.telegram.commands.executor import _TelegramCommandExecutor

    project = tmp_path / "proj"
    project.mkdir()
    config_hold.note_change(config_hold.root_of(project), ["hooks.json"], final=False)

    class Runner(ScriptRunner):
        async def run(self, prompt: str, resume: Any) -> Any:
            assert config_hold.unannounced() == []  # said before agy starts
            config_hold.note_change("/later", ["later.json"])
            async for evt in super().run(prompt, resume):
                yield evt

    transport = FakeTransport()
    runner = Runner([Return(answer="ok")], engine="antigravity")
    runtime = TransportRuntime(
        router=_make_router(runner),
        projects=ProjectsConfig(
            {"p": ProjectConfig(alias="p", path=project, worktrees_dir=Path(".w"))}, "p"
        ),
    )

    async def known(*_: Any) -> None:
        return None

    executor = _TelegramCommandExecutor(
        exec_cfg=make_cfg(transport, runner).exec_cfg,
        runtime=runtime,
        running_tasks={},
        scheduler=object(),  # type: ignore[arg-type]
        on_thread_known=known,
        engine_overrides_resolver=None,
        chat_id=CHAT,
        user_msg_id=7,
        thread_id=None,
        show_resume_line=True,
        stateful_mode=False,
        default_engine_override=None,
    )
    request = RunRequest(prompt="hi", context=RunContext(project="p"))
    await executor.run_one(request, mode=mode)  # type: ignore[arg-type]
    texts = [c["message"].text for c in transport.send_calls]
    assert sum("hooks.json" in t for t in texts) == 1
    # The run's own change: told by a final the chat got, else still owed.
    assert config_hold.unannounced() == (["/later"] if mode == "capture" else [])
