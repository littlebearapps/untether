"""#1850: Codex asks with its async question tool and waits inside the turn.

The fake app-server sends the question and then holds the turn until a
``turn/steer`` arrives, as codex-cli 0.179.0 does ("sleeping 720m"). The loop
tests go through ``run_main_loop`` with the chat on its default follow-up
setting (Queue), where a plain message would wait behind the very turn that
waits for it. What a turn that ends by itself does is in
``test_codex_async_questions.py`` (#1688). Last: a steer or an answer the turn
took but never read before it stopped is reported at once (#1876).
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests import test_codex_app_server_runner as _rt
from tests.telegram_fakes import FakeTransport
from tests.test_codex_app_server_runner import (
    THREAD,
    Fake,
    _completed,
    _known,
    _runner,
)
from tests.test_codex_async_questions import _QUESTIONS, _TITLE, _async_item
from tests.test_codex_plan_mode import _plan_item_frame
from tests.test_codex_questions import _cards, _closed, _labels, _tap
from tests.test_exec_bridge import _KeyboardPresenter, _make_edits, action_started
from tests.test_telegram_bridge import _388_loop_cfg, _388_msg
from untether import arrival_mode
from untether.events import EventFactory
from untether.interactive import questions, registry
from untether.interactive.questions import answer_ask_question
from untether.model import ActionEvent
from untether.runner import JsonlStreamState, _approval_pending, review_card
from untether.runner_bridge import ProgressEdits
from untether.runners import codex_app_server as gate
from untether.runners.mock import MockRunner
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.telegram import loop as loop_mod
from untether.telegram import settings_barrier
from untether.telegram import steer as steer_mod
from untether.telegram.approval_originator import (
    NOT_APPROVER_TEXT,
    NOT_ORIGINATOR_TEXT,
)
from untether.telegram.bridge import TelegramPresenter
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.commands.ask_question import AskQuestionCommand
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.loop import run_main_loop
from untether.telegram.types import TelegramCallbackQuery, TelegramVoice
from untether.utils import antigravity_plan as plan_mod
from untether.utils.paths import reset_run_channel_id, set_run_channel_id

pytestmark = pytest.mark.anyio

project = _rt.project
gate_calls = _rt.gate_calls

OTHER_RID = "req_other_run"
_PLAN_RUN = EngineRunOptions(permission_mode="ask", trigger_permission_mode="ask")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch, gate_calls: list[str]) -> Iterator[None]:
    monkeypatch.setattr(gate, "APP_SERVER_ACTIVE", True)
    # Other files leave theirs, and the shared thread id then can't be steered.
    monkeypatch.setattr(gate, "SPAWN_EXTRA_ARGS", None)
    monkeypatch.setattr(gate, "_PLAN_THREADS", set())
    gate._RUNS_BY_THREAD.clear()
    plan_mod._reset_for_tests()
    yield
    gate._RUNS_BY_THREAD.clear()
    plan_mod._reset_for_tests()
    registry.drop_session("claude-session")
    questions._ANSWERS.clear()
    questions._ANSWERED_ASK_FLOWS.clear()


def _item(item_id: str, *asked: dict[str, Any]) -> dict[str, Any]:
    frame = _async_item(list(asked))
    frame["params"]["item"]["id"] = item_id
    return frame


def _waiting(tmp_path: Path, *frames: dict[str, Any], **scenario: Any) -> Fake:
    return Fake(
        tmp_path,
        hold_turn=True,
        notifications=list(frames) or [_async_item()],
        **{"complete_after_steer": True, **scenario},
    )


def _steers(fake: Fake) -> list[str]:
    return [p["input"][0]["text"] for p in fake.requests("turn/steer")]


async def _drive(
    fake: Fake,
    on_cards: Callable[[list[str]], Awaitable[Any]] | None = None,
    *,
    cards: int = 1,
    stop: bool = False,
    options: EngineRunOptions | None = None,
) -> list[Any]:
    """Run to the end; ``on_cards`` gets the request ids from another task once
    ``cards`` questions are up, while the run's reader goes on. ``stop``: the
    /cancel path right after it."""
    events: list[Any] = []
    consume = anyio.CancelScope()

    async def act() -> None:
        assert on_cards is not None
        await on_cards([c.action.detail["request_id"] for c in _cards(events)])
        if stop:
            consume.cancel()

    with apply_run_options(options), anyio.fail_after(8):
        async with anyio.create_task_group() as tg:
            with consume:
                agen = _runner(fake).run("hello", None)
                try:
                    async for evt in agen:
                        events.append(evt)
                        if (
                            on_cards is not None
                            and _cards([evt])
                            and len(_cards(events)) == cards
                        ):
                            tg.start_soon(act)
                finally:
                    with anyio.CancelScope(shield=True):
                        await agen.aclose()
    return events


async def test_tap_reaches_the_waiting_turn(tmp_path: Path, project: Path) -> None:
    fake = _waiting(tmp_path)
    results: list[Any] = []

    async def tap(rids: list[str]) -> None:
        results.append(await _tap(rids[0], 1))

    with capture_logs() as logs:
        events = await _drive(fake, tap)
    (card,) = _cards(events)
    assert card.action.title == f"❓ {_TITLE}"
    assert _labels(card) == ["Python", "Bash", "Other (type reply)"]
    assert results == [True] and _steers(fake) == ["Bash"]
    rid = card.action.detail["request_id"]
    assert rid not in registry._REQUEST_TO_INPUT  # it held the answer
    (closed,) = _closed(events)
    assert closed.action.title == "❓ answered" and closed.action.id == card.action.id
    # The card says it, so there is no "steer received" row beside it.
    assert not [
        e for e in events if isinstance(e, ActionEvent) and e.action.detail.get("steer")
    ]
    done = _completed(events)
    assert done.answer == "done steered"  # the question isn't asked again
    assert review_card(done.usage) is None
    (log,) = [
        e for e in logs if e["event"] == "codex.app_server.async_question.answered"
    ]
    assert log["outcome"] == "steered" and "Bash" not in str(logs)


async def test_1928_an_open_question_is_an_open_request(
    tmp_path: Path, project: Path
) -> None:
    """The bridge reminds the chat of it after 10 minutes, whatever Codex does
    meanwhile (its newest row: "sleeping 720m"); not once it's answered."""
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    seen: list[Any] = []

    async def look(rids: list[str]) -> None:
        state = gate._RUNS_BY_THREAD[THREAD]
        edits.stream = JsonlStreamState(expected_session=None, engine_state=state)
        meta = registry._REQUEST_META[rids[0]]
        registry._REQUEST_META[rids[0]] = replace(
            meta, registered_at=meta.registered_at - 610
        )
        await edits.on_event(shown[-1])
        await edits.on_event(action_started("sleep", "tool", "sleeping 720m"))
        info = edits._pending_request_info()
        assert info is not None
        seen.append((info.kind, info.question, info.answerable_by_text))
        waited = edits._oldest_request_wait()
        assert waited is not None and 610 <= waited < 640
        assert _approval_pending(edits.stream) and edits._has_pending_approval()
        assert await answer_ask_question(rids[0], "Bash")
        assert not edits._has_pending_approval()

    shown: list[Any] = []
    build = gate.CodexAppServerRunner._ask_card

    def ask_card(*args: Any) -> Any:
        shown.append(build(*args))
        return shown[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gate.CodexAppServerRunner, "_ask_card", staticmethod(ask_card))
        await _drive(_waiting(tmp_path), look)
    assert seen == [("question", _TITLE, True)]


async def test_several_questions_name_what_each_answer_is_for(
    tmp_path: Path, project: Path
) -> None:
    asked = [{"title": "Which tree?", "options": ["Oak"]}, {"title": "File name?"}]
    frame = _item("a", *asked)
    # Untyped on the wire: a question without a title is left out.
    frame["params"]["item"]["questions"].append({"options": ["no title"]})
    fake = _waiting(tmp_path, frame)

    async def answer(rids: list[str]) -> None:
        flow = questions.get_ask_question_flow_by_id(rids[0])
        assert flow is not None and len(flow.questions) == 2
        assert questions.record_ask_answer(flow, "Oak")
        assert not questions.record_ask_answer(flow, "tree.md")
        await questions.answer_ask_question_with_options(rids[0])

    await _drive(fake, answer)
    assert _steers(fake) == ["Q: Which tree?\nA: Oak\n\nQ: File name?\nA: tree.md"]


async def test_the_unanswered_one_of_two_questions_stays(
    tmp_path: Path, project: Path
) -> None:
    """Two calls in one turn, the second answered: the first is in the final."""
    other = {"title": "Which tree?", "options": ["Oak", "Elm"]}
    fake = _waiting(
        tmp_path, _item("a", _QUESTIONS[0]), _item("b", other), _item("b", other)
    )

    async def answer(rids: list[str]) -> None:
        assert await answer_ask_question(rids[1], "Oak")

    events = await _drive(fake, answer, cards=2)
    assert len(_cards(events)) == 2  # the repeated item gave no third card
    assert _steers(fake) == ["Q: Which tree?\nA: Oak"]
    assert sorted(c.action.title for c in _closed(events)) == [
        "❓ answered",
        "❓ no answer before the turn ended",
    ]
    done = _completed(events)
    assert _TITLE in done.answer and "Which tree?" not in done.answer
    card = review_card(done.usage)
    assert card is not None and _TITLE in card["text"]


async def test_a_steer_with_two_questions_open_closes_neither(
    tmp_path: Path, project: Path
) -> None:
    fake = _waiting(
        tmp_path, _item("a", _QUESTIONS[0]), _item("b", {"title": "Which tree?"})
    )

    async def steer(_rids: list[str]) -> None:
        await gate.STEER_BACKEND.steer(THREAD, "Oak", command_uuid="u1")

    events = await _drive(fake, steer, cards=2)
    assert {c.action.title for c in _closed(events)} == {
        "❓ no answer before the turn ended"
    }
    answer = _completed(events).answer
    assert _TITLE in answer and "Which tree?" in answer


async def test_a_steer_never_answers_a_question_asked_since(
    tmp_path: Path, project: Path
) -> None:
    """Who may answer was checked before it: the steer goes in, no more."""
    fake = _waiting(tmp_path)

    async def steer(_rids: list[str]) -> None:
        await gate.steer_into_session(
            THREAD, "Bash", command_uuid="u1", known_questions=[]
        )

    events = await _drive(fake, steer)
    (closed,) = _closed(events)
    assert closed.action.title == "❓ no answer before the turn ended"
    assert _TITLE in _completed(events).answer


@pytest.mark.parametrize("second", ["/steer", "card"])
async def test_1850_the_first_of_two_answers_closes_the_card(
    tmp_path: Path, project: Path, second: str
) -> None:
    """Codex reads one answer while another is on its way: the question is
    answered, and the final doesn't ask it again."""
    fake = _waiting(tmp_path, steer_echo_first_only=True)

    async def answer_twice(rids: list[str]) -> None:
        await gate.STEER_BACKEND.steer(THREAD, "Bash", command_uuid="u1")
        if second == "card":
            await answer_ask_question(rids[0], "Python")
        else:
            await gate.STEER_BACKEND.steer(THREAD, "Python", command_uuid="u2")

    events = await _drive(fake, answer_twice)
    assert _steers(fake) == ["Bash", "Python"]
    (closed,) = _closed(events)
    assert closed.action.title == "❓ answered"
    assert closed.action.detail["absorbed_command_uuid"] == "u1"
    assert _completed(events).answer == "done steered"


@pytest.mark.parametrize("second", ["/steer", "card"])
async def test_1876_the_second_of_two_answers_never_read_is_reported(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """Codex reads the first and ends its turn: the second is lost, and its
    sender hears that at the turn's end."""
    told: list[tuple[str, Any]] = []

    async def notify(_state: Any, kind: str, payload: Any) -> None:
        told.append((kind, payload))

    monkeypatch.setattr(gate, "_notify", notify)
    fake = _waiting(tmp_path, steer_echo_first_only=True)
    card_uuid: list[str] = []

    async def answer_twice(rids: list[str]) -> None:
        cards = gate._RUNS_BY_THREAD[THREAD].cards
        assert cards is not None
        card_uuid.append(cards.pending[rids[0]].answer_uuid)
        await gate.STEER_BACKEND.steer(THREAD, "Bash", command_uuid="u1")
        if second == "card":
            await answer_ask_question(rids[0], "Python")
        else:
            await gate.STEER_BACKEND.steer(THREAD, "Python", command_uuid="u2")

    await _drive(fake, answer_twice)
    lost = card_uuid if second == "card" else ["u2"]
    assert [p for kind, p in told if kind == "not_run"] == [
        {"command_uuids": lost, "answers": lost if second == "card" else []}
    ]


async def test_refused_answer_is_not_lost(tmp_path: Path, project: Path) -> None:
    """The turn ended first: the final asks."""
    fake = _waiting(tmp_path, steer_error="no active turn to steer")
    results: list[bool] = []

    async def answer(rids: list[str]) -> None:
        results.append(await answer_ask_question(rids[0], "Bash"))

    done = _completed(await _drive(fake, answer))
    assert results == [False]
    assert _TITLE in done.answer and review_card(done.usage) is not None


async def test_an_answer_codex_never_read_is_not_answered(
    tmp_path: Path, project: Path
) -> None:
    """The turn ends before Codex reads the steer: the final asks again."""
    fake = _waiting(tmp_path, steer_complete_first=True, complete_after_steer=False)
    events = await _drive(fake, lambda rids: answer_ask_question(rids[0], "Bash"))
    (closed,) = _closed(events)
    assert closed.action.title == "❓ no answer before the turn ended"
    assert _TITLE in _completed(events).answer


async def test_turn_that_does_not_wait_asks_once(tmp_path: Path, project: Path) -> None:
    fake = Fake(tmp_path, notifications=[_async_item()], messages=[])
    events = await _drive(fake)
    (closed,) = _closed(events)
    assert closed.action.id == _cards(events)[0].action.id
    done = _completed(events)
    assert done.answer.count(_TITLE) == 1 and review_card(done.usage) is not None
    rid = _cards(events)[0].action.detail["request_id"]
    assert questions.get_ask_question_flow_by_id(rid) is None
    assert not await answer_ask_question(rid, "Bash") and _steers(fake) == []


async def test_cancel_drops_the_question(tmp_path: Path, project: Path) -> None:
    fake = _waiting(tmp_path)
    rids: list[str] = []

    async def note(open_now: list[str]) -> None:
        rids.extend(open_now)

    await _drive(fake, note, stop=True)
    assert len(fake.requests("turn/interrupt")) == 1
    assert questions.get_ask_question_flow_by_id(rids[0]) is None
    assert rids[0] not in questions.open_ask_requests(0)
    assert not await answer_ask_question(rids[0], "Bash")
    assert _steers(fake) == []


@pytest.mark.parametrize(
    "options",
    [
        EngineRunOptions(unattended_trigger="cron:nightly"),
        EngineRunOptions(ask_questions=False),
    ],
)
async def test_nobody_to_ask_gets_no_card(
    tmp_path: Path, project: Path, options: EngineRunOptions
) -> None:
    fake = Fake(tmp_path, notifications=[_async_item()], messages=[])
    events = await _drive(fake, options=options)
    assert _cards(events) == [] and _closed(events) == []
    assert _TITLE in _completed(events).answer


@pytest.mark.parametrize(
    ("options", "row"),
    [
        (
            EngineRunOptions(unattended_trigger="cron:nightly"),
            "codex.unattended_deny",
        ),
        (EngineRunOptions(ask_questions=False), "codex.question_off"),
    ],
)
async def test_1882_nobody_to_ask_ends_the_wait(
    tmp_path: Path, project: Path, options: EngineRunOptions, row: str
) -> None:
    """The turn is held until a steer comes: it used to wait for 12 hours."""
    fake = _waiting(tmp_path, config=_known(project))
    events = await _drive(fake, options=options)
    assert _steers(fake) == [gate._NOBODY_ANSWERS]
    # One quiet row, no card, and no "steer received" for a text nobody sent.
    assert [e.action.id for e in events if isinstance(e, ActionEvent)] == [row]
    done = _completed(events)
    assert done.ok and _TITLE in done.answer and "done steered" in done.answer
    denied = (done.usage or {}).get("unattended")
    if options.unattended_trigger:
        assert denied["denied"] == {"question": 1}
        assert denied["hint"] == gate._QUESTION_HINT
    else:
        assert denied is None


@pytest.mark.parametrize("trigger", ["cron:nightly", "webhook:push"])
@pytest.mark.parametrize("mode", ["plan", "safe"])
async def test_1882_the_footer_says_what_helps(
    tmp_path: Path, project: Path, mode: str, trigger: str
) -> None:
    """A looser permission mode would not have answered the question."""
    options = EngineRunOptions(permission_mode=mode, unattended_trigger=trigger)
    done = _completed(await _drive(_waiting(tmp_path), options=options))
    assert (done.usage or {})["unattended"]["hint"] == gate._QUESTION_HINT


def _asked_state() -> Any:
    state = gate.AppServerRunState(factory=EventFactory("codex"))
    state.thread_id, state.turn_id, state.turn_open = THREAD, "turn-2", True
    state.ask_questions = False
    return state


@pytest.mark.parametrize(("asked_in", "steers"), [("turn-2", 1), ("turn-1", 0)])
def test_1882_a_question_of_an_earlier_turn_is_not_this_ones(
    tmp_path: Path, asked_in: str, steers: int
) -> None:
    state = _asked_state()
    item = _async_item()["params"]["item"]
    _runner(Fake(tmp_path))._item_rows("completed", item, state=state, turn_id=asked_in)
    assert len(state.outbox) == len(state.async_questions) == steers


@pytest.mark.parametrize("change", [None, "turn_open", "turn_id", "steer_closed"])
async def test_1882_the_steer_is_only_for_the_turn_that_asked(
    change: str | None,
) -> None:
    """It can wait for the writer while the turn ends or a /cancel comes."""
    state, written = _asked_state(), []

    class Peer:
        closed_reason = None

        async def submit(self, method: str, params: Any, *, guard: Any) -> None:
            if change is not None:
                setattr(
                    state,
                    change,
                    {"turn_id": "turn-3"}.get(change, change != "turn_open"),
                )
            if not guard():
                raise gate.CodexRpcClosed("guard")
            written.append(method)

    await gate.CodexAppServerRunner._send_nobody_answers(
        state, Peer(), {"expectedTurnId": "turn-2"}
    )
    assert written == ([] if change else ["turn/steer"])


async def test_1882_a_broken_pipe_still_ends_the_run() -> None:
    class Peer:
        closed_reason = None  # as codex_rpc leaves it for a failed write

        async def submit(self, *_: Any, **__: Any) -> None:
            raise gate.CodexRpcClosed("BrokenResourceError")

    with pytest.raises(gate.CodexRpcClosed):
        await gate.CodexAppServerRunner._send_nobody_answers(
            _asked_state(), Peer(), {"expectedTurnId": "turn-2"}
        )


async def test_1882_a_refused_steer_is_not_the_runs_error(
    tmp_path: Path, project: Path
) -> None:
    fake = _waiting(tmp_path, steer_error="no active turn to steer")
    events = await _drive(fake, options=EngineRunOptions(ask_questions=False))
    assert _completed(events).ok


# --- through the main loop, Follow-up on Queue -------------------------------------


def _ask_from_another_run() -> None:
    registry.register(OTHER_RID, session_key="claude-session", tool_name="ask")
    registry._REQUEST_TO_THREAD[OTHER_RID] = None
    questions._PENDING_ASK_REQUESTS[OTHER_RID] = (123, "Which gem?")


def _buttons(message: Any) -> list[str]:
    rows = (message.extra.get("reply_markup") or {}).get("inline_keyboard", [])
    return [b["callback_data"] for row in rows for b in row]


async def _chat(
    fake: Fake,
    *steps: Callable[[str, int], Any],
    monkeypatch: pytest.MonkeyPatch,
    live: bool = False,
    pause: bool = True,
    state_dir: Path | None = None,
    shown: bool = True,
    **settings: Any,
) -> Any:
    """``hello`` starts the run; once the question and its push are out, each
    step (request id, card's message id) makes an update. ``state_dir``: the
    chat has a session and settings of its own, kept there. ``shown=False``:
    the question's card never gets its turn in a busy chat (#1917)."""
    if not shown:
        original = ProgressEdits.on_event

        async def held_up(self: ProgressEdits, evt: Any) -> None:
            if isinstance(evt, ActionEvent) and evt.action.detail.get("ask_flow"):
                await anyio.sleep_forever()
            await original(self, evt)

        monkeypatch.setattr(ProgressEdits, "on_event", held_up)
    monkeypatch.setattr(loop_mod, "TAP_GUARD_S", 0.0)
    runner: Any = _runner(fake)
    runner.keep_live, runner.live_poll_s = live, 0.05
    cfg, transport = _388_loop_cfg(runner, originator_only=False)
    cfg.bot_id = 999
    if state_dir is not None:
        cfg.session_mode = "chat"
        cfg.runtime._config_path = state_dir / "untether.toml"
    for name, value in settings.items():
        setattr(cfg, name, value)
    # The mock presenter draws no buttons.
    cfg.exec_cfg = replace(cfg.exec_cfg, presenter=TelegramPresenter())

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        yield _388_msg("hello", 1, message_id=500)
        while not shown and not (asked := questions.open_ask_requests(123)):
            await anyio.sleep(0.01)
        if not shown:
            for step in steps:
                yield step(asked[0], 0)
                await anyio.sleep(0.05)
            return
        while not (
            cards := [c for c in transport.edit_calls if "aq:opt" in str(c["message"])]
        ) or not any(
            "Question from Codex" in c["message"].text for c in transport.send_calls
        ):
            await anyio.sleep(0.01)
        (rid,) = [r for r in questions.open_ask_requests(123) if r.startswith("cx_")]
        assert _TITLE in cards[-1]["message"].text
        assert _buttons(cards[-1]["message"])[0] == f"aq:opt:0:q0:{rid}"
        flow = questions.get_ask_question_flow_by_id(rid)
        assert flow is not None
        flow.asked_at -= 3600  # read long ago
        for step in steps:
            update = step(rid, cards[-1]["ref"].message_id)
            yield await update if isinstance(update, Awaitable) else update
            if pause:
                await anyio.sleep(0.05)

    with anyio.fail_after(30):
        await run_main_loop(cfg, poller)
    transport.bot = cfg.bot
    return transport


def _typed(text: str) -> Callable[[str, int], Any]:
    return lambda _rid, _card: _388_msg(text, 1, message_id=501)


def _reply(text: str) -> Callable[[str, int], Any]:
    return lambda _rid, card: replace(
        _388_msg(text, 1, message_id=501),
        reply_to_message_id=card,
        reply_to_text=f"❓ {_TITLE}",
        reply_to_is_self=True,
    )


def _press(data: str) -> Callable[[str, int], Any]:
    return lambda rid, card: TelegramCallbackQuery(
        transport="telegram",
        chat_id=123,
        message_id=card,
        callback_query_id=f"cb-{data}",
        data=f"{data}:q0:{rid}",
        sender_id=1,
    )


@pytest.mark.parametrize(
    ("steps", "sent"),
    [
        ([_typed("Bash, please")], "Bash, please"),
        ([_reply("Bash, please")], "Bash, please"),
        ([_press("aq:opt:1")], "Bash"),
        ([_press("aq:other"), _typed("Zig")], "Zig"),
    ],
    ids=["typed", "reply", "tap", "other"],
)
async def test_the_chat_can_answer_while_codex_waits(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[Callable[[str, int], Any]],
    sent: str,
) -> None:
    fake = _waiting(tmp_path)
    transport = await _chat(fake, *steps, monkeypatch=monkeypatch)
    assert _steers(fake) == [sent]
    assert len(fake.requests("turn/start")) == 1  # nothing queued behind it
    assert any("done steered" in c["message"].text for c in transport.send_calls)
    push = next(
        c for c in transport.send_calls if "Question from Codex" in c["message"].text
    )
    assert push["options"].notify is True and _TITLE[:20] in push["message"].text


async def test_an_answer_the_turn_refuses_is_no_prompt(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat may be on another run by then, so it says so instead."""
    fake = _waiting(tmp_path, steer_error="no active turn to steer")
    transport = await _chat(fake, _typed("Zig"), monkeypatch=monkeypatch)
    assert len(fake.requests("turn/start")) == 1
    assert any(
        "Failed to send answers" in c["message"].text for c in transport.send_calls
    )


async def test_other_updates_go_on_while_codex_confirms(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex never confirms: what comes next isn't held up, and a second quick
    message isn't taken for the answer to another question that is open."""
    monkeypatch.setattr(gate, "STEER_RESPONSE_S", 1.5)
    fake = _waiting(tmp_path, steer_no_response=True)
    seen: list[tuple[bool, float]] = []
    started: list[float] = []

    def answer(rid: str, card: int) -> Any:
        started.append(time.monotonic())
        return _typed("Bash")(rid, card)

    def quick(rid: str, _card: int) -> Any:
        closed = questions.get_ask_question_flow_by_id(rid) is None
        seen.append((closed, time.monotonic() - started[0]))
        _ask_from_another_run()
        monkeypatch.setattr(loop_mod, "TAP_GUARD_S", 2.0)
        return _388_msg("or Python", 1, message_id=502)

    def check(_rid: str, card: int) -> Any:
        seen.append((OTHER_RID in questions._PENDING_ASK_REQUESTS, 0.0))
        return replace(_388_msg("/cancel", 1, message_id=503), reply_to_message_id=card)

    transport = await _chat(
        fake, answer, quick, check, monkeypatch=monkeypatch, pause=False
    )
    assert [ok for ok, _ in seen] == [True, True] and seen[0][1] < 1.0
    assert _steers(fake) == ["Bash"]
    assert any(
        "That's a new question" in c["message"].text for c in transport.send_calls
    )


async def test_steer_answers_beside_another_runs_question(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/steer`` was queued behind any open question in the topic."""
    fake = _waiting(tmp_path)

    def steer(_rid: str, card: int) -> Any:
        _ask_from_another_run()
        return replace(
            _388_msg("/steer Bash", 1, message_id=501),
            reply_to_message_id=card,
            reply_to_text=f"❓ {_TITLE}",
            reply_to_is_self=True,
        )

    transport = await _chat(fake, steer, monkeypatch=monkeypatch)
    assert _steers(fake) == ["Bash"]
    assert OTHER_RID in questions._PENDING_ASK_REQUESTS  # still open
    # It was the answer: the final doesn't ask again.
    final = next(c for c in transport.send_calls if "done steered" in c["message"].text)
    assert _TITLE not in final["message"].text


def _sent_by(sender_id: int, *, voice: bool) -> Callable[[str, int], Any]:
    """``/steer Bash``, or a voice note that says "Bash", as a reply to the card."""

    def step(_rid: str, card: int) -> Any:
        return replace(
            _388_msg("" if voice else "/steer Bash", sender_id, message_id=501),
            reply_to_message_id=card,
            reply_to_text=f"❓ {_TITLE}",
            reply_to_is_self=True,
            voice=TelegramVoice(
                file_id="v",
                mime_type="audio/ogg",
                file_size=1,
                duration=1,
                raw={},
            )
            if voice
            else None,
        )

    return step


@pytest.mark.parametrize("voice", [False, True], ids=["steer", "voice"])
@pytest.mark.parametrize(
    ("sender_id", "settings", "refusal"),
    [
        (2, {"approver_user_ids": (1,)}, NOT_APPROVER_TEXT),
        (2, {"approval_originator_only": True}, NOT_ORIGINATOR_TEXT),
        (1, {"approver_user_ids": (1,), "approval_originator_only": True}, None),
    ],
    ids=["not-approver", "not-originator", "allowed"],
)
async def test_a_steer_answers_only_for_who_may_answer(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    voice: bool,
    sender_id: int,
    settings: dict[str, Any],
    refusal: str | None,
) -> None:
    """Person 1 started the run."""

    async def heard(**_: Any) -> str:
        return "Bash"

    monkeypatch.setattr(loop_mod, "transcribe_voice", heard)
    fake = _waiting(tmp_path)
    left_open: list[bool] = []
    refused = anyio.Event()
    check = steer_mod.answer_refusal

    def checked(*args: Any, **kwargs: Any) -> str | None:
        if (said := check(*args, **kwargs)) is not None:
            refused.set()
        return said

    monkeypatch.setattr(steer_mod, "answer_refusal", checked)

    async def steps_over(rid: str, card: int) -> Any:
        await refused.wait()  # a voice note takes its time
        left_open.append(questions.get_ask_question_flow_by_id(rid) is not None)
        return _press("aq:opt:0")(rid, card)  # person 1 ends the turn

    steps = [_sent_by(sender_id, voice=voice)]
    if refusal is not None:
        steps.append(steps_over)
    transport = await _chat(
        fake,
        *steps,
        monkeypatch=monkeypatch,
        followup_mode="steer",
        voice_transcription=True,
        **settings,
    )
    sent = [c["message"].text for c in transport.send_calls]
    if refusal is None:
        assert _steers(fake) == ["(voice transcribed) Bash" if voice else "Bash"]
        assert NOT_APPROVER_TEXT not in sent and NOT_ORIGINATOR_TEXT not in sent
    else:
        assert sent.count(refusal) == 1 and left_open == [True]
        assert _steers(fake) == ["Python"]  # only the tap
    assert len(fake.requests("turn/start")) == 1  # nor queued as a prompt


_UNREAD = "Codex stopped before it read"
_ACCEPTED_LATE = {"steer_complete_first": True, "steer_echo_first_only": True}


@pytest.mark.parametrize("live", [True, False], ids=["live", "per-run"])
@pytest.mark.parametrize(
    ("step", "scenario", "notice"),
    [
        (_reply("/steer Bash"), {"steer_unread": "interrupted"}, "this message"),
        (_typed("Bash"), {"steer_unread": "interrupted"}, "your answer"),
        (_press("aq:opt:1"), {"steer_unread": "interrupted"}, "your answer"),
        # The final asks the question again.
        (_press("aq:opt:1"), {"steer_unread": "completed"}, "your answer"),
        (_reply("/steer Bash"), {"steer_unread": "completed"}, "this message"),
        # #1911: Codex accepts it only once its turn is over.
        (_reply("/steer Bash"), _ACCEPTED_LATE, "this message"),
        (_reply("/steer Bash"), {"steer_read_then": "interrupted"}, None),
        (_press("aq:opt:1"), {"steer_read_then": "interrupted"}, None),
    ],
    ids=[
        "steer",
        "typed",
        "tap",
        "completed",
        "completed-steer",
        "late",
        "steer-read",
        "tap-read",
    ],
)
async def test_1876_a_steer_the_turn_never_read_is_reported_once(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    live: bool,
    step: Callable[[str, int], Any],
    scenario: dict[str, Any],
    notice: str | None,
) -> None:
    monkeypatch.setattr(gate, "_live_settings", lambda: (True, 0.5, 14400.0))
    fake = _waiting(tmp_path, complete_after_steer=False, **scenario)
    cards: list[int] = []

    def noted(rid: str, card: int) -> Any:
        cards.append(card)
        return step(rid, card)

    with capture_logs() as logs:
        # Until the run is over: its end says nothing a second time.
        transport = await _chat(fake, noted, monkeypatch=monkeypatch, live=live)
    assert len(_steers(fake)) == 1
    lost = [c for c in transport.send_calls if "send it again" in c["message"].text]
    if notice is None:
        assert lost == []
        return
    (told,) = lost
    replied = told["options"].reply_to.message_id
    tapped = isinstance(step("", 0), TelegramCallbackQuery)
    assert replied == (cards[0] if tapped else 501)
    if live:
        assert told["message"].text == (
            f"\N{WARNING SIGN} {_UNREAD} {notice} — please send it again."
        )
        # At the turn's end, not when the session closes.
        names = [e["event"] for e in logs]
        assert names.index("codex.steer.not_run") < names.index(
            "codex.live_session.closed"
        )


async def test_1911_an_ordinary_steer_accepted_too_late_is_reported(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two questions open it answers neither."""
    told: list[tuple[str, Any]] = []

    async def notify(_state: Any, kind: str, payload: Any) -> None:
        told.append((kind, payload))

    monkeypatch.setattr(gate, "_notify", notify)
    monkeypatch.setattr(gate, "_live_settings", lambda: (True, 0.5, 14400.0))
    build = _runner

    def live(fake: Fake) -> Any:
        runner = build(fake)
        runner.keep_live, runner.live_poll_s = True, 0.05
        return runner

    monkeypatch.setitem(globals(), "_runner", live)
    fake = _waiting(
        tmp_path,
        _item("a", _QUESTIONS[0]),
        _item("b", {"title": "Which tree?"}),
        complete_after_steer=False,
        **_ACCEPTED_LATE,
    )

    async def steer(_rids: list[str]) -> None:
        await gate.STEER_BACKEND.steer(THREAD, "Use uv", command_uuid="u1")

    await _drive(fake, steer, cards=2)
    assert [p for k, p in told if k == "not_run"] == [{"command_uuids": ["u1"]}]


async def test_1911_a_tap_accepted_too_late_is_answered_once(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "_live_settings", lambda: (True, 0.5, 14400.0))
    fake = _waiting(tmp_path, complete_after_steer=False, **_ACCEPTED_LATE)
    transport = await _chat(
        fake, _press("aq:opt:1"), monkeypatch=monkeypatch, live=True
    )
    said = [c["message"].text for c in transport.send_calls]
    assert len([t for t in said if "send it again" in t or "Failed to send" in t]) == 1


@pytest.mark.parametrize("read", [True, False])
@pytest.mark.parametrize("step", [_reply("/steer Bash"), _press("aq:opt:1")])
async def test_1911_read_while_the_run_is_cancelled(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: Callable[[str, int], Any],
    read: bool,
) -> None:
    """``/cancel`` right after: Codex reads it before it ends the turn."""
    fake = _waiting(
        tmp_path,
        complete_after_steer=False,
        steer_echo_first_only=True,
        steer_read_on_interrupt=read,
    )

    accepted = anyio.Event()
    answered = gate.CodexAppServerRunner._on_steer_response

    def on_response(msg: Any, state: Any) -> None:
        answered(msg, state)
        accepted.set()

    monkeypatch.setattr(
        gate.CodexAppServerRunner, "_on_steer_response", staticmethod(on_response)
    )

    async def cancel(_rid: str, _card: int) -> Any:
        await accepted.wait()
        return _388_msg("/cancel", 1, message_id=530)

    transport = await _chat(fake, step, cancel, monkeypatch=monkeypatch, live=True)
    lost = [c for c in transport.send_calls if "send it again" in c["message"].text]
    assert len(lost) == (0 if read else 1)


@pytest.mark.parametrize(
    ("scenario", "auto"),
    [
        ({"steer_unread": "completed"}, False),
        # The turn is over before Codex has even confirmed the answer.
        ({"steer_complete_first": True}, False),
        ({"steer_read_then": "completed"}, True),
    ],
    ids=["unread", "unconfirmed", "read"],
)
async def test_1874_plan_auto_waits_when_codex_missed_the_answer(
    tmp_path: Path, project: Path, scenario: dict[str, Any], auto: bool
) -> None:
    """ "No, leave X alone" came too late for the plan, so nothing is approved."""
    fake = _waiting(
        tmp_path,
        _plan_item_frame(),
        _async_item(),
        complete_after_steer=False,
        **scenario,
    )
    events = await _drive(
        fake,
        lambda rids: answer_ask_question(rids[0], "No, leave X alone"),
        options=EngineRunOptions(permission_mode="plan-auto"),
    )
    card = review_card(_completed(events).usage)
    assert card is not None
    assert card.get("auto_approve", False) is auto
    assert plan_mod.approval_stands(card["id"]) is auto
    assert (plan_mod.LAST_MESSAGE_UNREAD in card["text"]) is not auto
    assert bool(card["buttons"]) is not auto


@pytest.mark.parametrize("kind", ["text", "voice", "directive", "/steer"])
async def test_1868_what_is_no_answer_leaves_the_question_open(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Follow-up on Steer and resume lines hidden: a reply to an old finished
    answer went into the waiting turn, and that used the question up."""

    async def transcribe(**_kwargs: Any) -> str:
        return "which planet?"

    monkeypatch.setattr(loop_mod, "transcribe_voice", transcribe)
    fake = _waiting(tmp_path)
    left_open: list[bool] = []
    text = {"voice": "", "directive": "/codex which planet?"}.get(
        kind, "which planet?" if kind == "text" else "/steer which planet?"
    )

    def ask(_rid: str, _card: int) -> Any:
        return replace(
            _388_msg(text, 1, message_id=501),
            voice=TelegramVoice("v", None, None, None, {}) if kind == "voice" else None,
            **(
                {}
                if kind == "directive"
                else {
                    "reply_to_message_id": 77,
                    "reply_to_text": "done · codex · 3s\n\nMars",
                    "reply_to_is_self": True,
                }
            ),
        )

    def then_tap(rid: str, card: int) -> Any:
        left_open.append(questions.get_ask_question_flow_by_id(rid) is not None)
        return _press("aq:opt:0")(rid, card)

    async def end_the_next_run(rid: str, card: int) -> Any:
        """It asks the same question."""
        while not (now := [r for r in questions.open_ask_requests(123) if r != rid]):
            await anyio.sleep(0.01)
        assert await answer_ask_question(now[0], "Python")
        return _press("aq:opt:0")(rid, card)  # an old button: nothing

    steps = [ask] if kind == "/steer" else [ask, then_tap, end_the_next_run]
    await _chat(
        fake,
        *steps,
        monkeypatch=monkeypatch,
        followup_mode="steer",
        voice_transcription=True,
        show_resume_line=False,
        state_dir=tmp_path,
    )
    if kind == "/steer":  # asked for by name
        (steered,) = _steers(fake)
        assert steered.startswith("which planet?")
        return
    assert left_open == [True] and _steers(fake) == ["Python", "Python"]
    asked = [p["input"][0]["text"] for p in fake.requests("turn/start")]
    assert len(asked) == 2 and "which planet?" in asked[1]  # a prompt of its own


def _switch(command: str) -> Callable[[str, int], Any]:
    return lambda _rid, _card: _388_msg(command, 1, message_id=500 + len(command))


_STRICTER = "stricter than this run's, so your answer wasn't sent"


@pytest.mark.parametrize("quick", [False, True], ids=["landed", "on its way"])
@pytest.mark.parametrize(
    "answer",
    [
        _typed("change X"),
        _reply("change X"),
        _reply("/steer change X"),
        _press("aq:opt:1"),
        _press("aq:other"),
    ],
    ids=["typed", "reply", "steer", "tap", "other"],
)
async def test_1850_no_answer_goes_into_a_looser_turn(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[str, int], Any],
    quick: bool,
) -> None:
    """The run may write; the person switches to a stricter mode, then answers.
    Back in the old mode, the answer goes in."""
    if quick:
        original = ChatPrefsStore.set_engine_override

        async def slow(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
            await anyio.sleep(0.4)
            await original(self, *args, **kwargs)

        monkeypatch.setattr(ChatPrefsStore, "set_engine_override", slow)
    fake = _waiting(tmp_path)
    seen: list[Any] = []

    def answering(rid: str, card: int) -> Any:
        update = answer(rid, card)
        if isinstance(update, TelegramCallbackQuery):
            return update
        return replace(update, message_id=520)

    async def back(rid: str, _card: int) -> Any:
        await anyio.sleep(0.8 if quick else 0.1)
        seen.append((questions.get_ask_question_flow_by_id(rid), _steers(fake)))
        return _388_msg("/planmode off", 1, message_id=530)

    async def tap(rid: str, card: int) -> Any:
        await anyio.sleep(0.8 if quick else 0.1)
        return _press("aq:opt:0")(rid, card)

    transport = await _chat(
        fake,
        _switch("/planmode on"),
        answering,
        back,
        tap,
        monkeypatch=monkeypatch,
        pause=not quick,
        state_dir=tmp_path,
    )
    ((flow, steered),) = seen
    assert flow is not None and steered == []  # still open, nothing sent
    assert _steers(fake) == ["Python"]
    said = [c["message"].text for c in transport.send_calls]
    said += [str(c.get("text")) for c in transport.bot.callback_calls]
    (refusal,) = [text for text in said if _STRICTER in text]
    assert "now Plan first" in refusal and len(refusal) <= 200


@pytest.mark.parametrize(
    "answer",
    [_typed("change X"), _reply("/steer change X"), _press("aq:opt:1")],
    ids=["typed", "steer", "tap"],
)
async def test_1850_no_answer_while_a_settings_command_takes_too_long(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[str, int], Any],
) -> None:
    """The wait ran out, and the answer went in as if the mode had been saved."""
    release = anyio.Event()
    original = ChatPrefsStore.set_engine_override

    async def held(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await release.wait()
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", held)
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    fake = _waiting(tmp_path)
    seen: list[Any] = []

    def answering(rid: str, card: int) -> Any:
        update = answer(rid, card)
        if isinstance(update, TelegramCallbackQuery):
            return update
        return replace(update, message_id=520)

    async def cancel(rid: str, _card: int) -> Any:
        await anyio.sleep(0.4)
        seen.append((questions.get_ask_question_flow_by_id(rid), _steers(fake)))
        release.set()
        return _388_msg("/cancel", 1, message_id=530)

    transport = await _chat(
        fake,
        _switch("/planmode on"),
        answering,
        cancel,
        monkeypatch=monkeypatch,
        state_dir=tmp_path,
    )
    ((flow, steered),) = seen
    assert flow is not None and steered == []
    said = [c["message"].text for c in transport.send_calls]
    said += [str(c.get("text")) for c in transport.bot.callback_calls]
    assert len([t for t in said if "still being handled" in t]) == 1


@pytest.mark.parametrize(
    "answer",
    [_typed("Bash"), _reply("/steer Bash")],
    ids=["typed", "steer"],
)
async def test_1133_an_approver_removed_while_the_answer_waits(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[str, int], Any],
) -> None:
    """Who may answer is looked at again once the settings command is done."""
    release = anyio.Event()
    original = ChatPrefsStore.set_engine_override

    async def held(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await release.wait()
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_engine_override", held)
    cfgs: list[Any] = []
    main_loop = run_main_loop

    async def with_cfg(cfg: Any, poller: Any) -> None:
        cfgs.append(cfg)
        await main_loop(cfg, poller)

    monkeypatch.setitem(globals(), "run_main_loop", with_cfg)
    fake = _waiting(tmp_path)

    def answering(rid: str, card: int) -> Any:
        return replace(answer(rid, card), message_id=520)

    async def tap(rid: str, card: int) -> Any:
        await anyio.sleep(0.2)
        cfgs[0].approver_user_ids = (9,)
        release.set()
        sent = cfgs[0].exec_cfg.transport.send_calls
        while not _steers(fake) and not any(
            c["message"].text == NOT_APPROVER_TEXT for c in sent
        ):
            await anyio.sleep(0.01)  # until it was refused, or got through
        cfgs[0].approver_user_ids = ()
        return _press("aq:opt:0")(rid, card)  # ends the turn

    transport = await _chat(
        fake,
        _switch("/planmode off"),
        answering,
        tap,
        monkeypatch=monkeypatch,
        state_dir=tmp_path,
    )
    assert _steers(fake) == ["Python"]  # only the tap
    said = [c["message"].text for c in transport.send_calls]
    assert said.count(NOT_APPROVER_TEXT) == 1


@pytest.mark.parametrize(
    "answer",
    [_typed("change X"), _press("aq:opt:1")],
    ids=["typed", "tap"],
)
async def test_1850_an_answer_does_not_wait_for_a_commands_reply(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[str, int], Any],
) -> None:
    """The stricter mode is saved; only the reply that says so is slow."""
    release = anyio.Event()
    original = FakeTransport.send

    async def slow_send(self: Any, **kwargs: Any) -> Any:
        reply_to = kwargs["options"].reply_to if kwargs.get("options") else None
        if reply_to is not None and reply_to.message_id == 512:  # /planmode on
            await release.wait()
        return await original(self, **kwargs)

    monkeypatch.setattr(FakeTransport, "send", slow_send)
    fake = _waiting(tmp_path)

    def answering(rid: str, card: int) -> Any:
        update = answer(rid, card)
        if isinstance(update, TelegramCallbackQuery):
            return update
        return replace(update, message_id=520)

    async def cancel(_rid: str, _card: int) -> Any:
        await anyio.sleep(0.3)
        seen.append(len(_steers(fake)))
        release.set()
        return _388_msg("/cancel", 1, message_id=530)

    seen: list[int] = []
    transport = await _chat(
        fake,
        _switch("/planmode on"),
        answering,
        cancel,
        monkeypatch=monkeypatch,
        state_dir=tmp_path,
    )
    assert seen == [0]
    said = [c["message"].text for c in transport.send_calls]
    said += [str(c.get("text")) for c in transport.bot.callback_calls]
    assert [t for t in said if _STRICTER in t]  # judged by the new mode


@pytest.mark.parametrize("change", ["mode", "cancel", None])
async def test_1850_an_answer_waiting_for_the_writer_is_judged_again(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    """The tap has passed its checks; the stricter mode (or a ``/cancel``) is
    saved while another write is on its way to Codex."""
    fake = _waiting(tmp_path, complete_after_steer=False, steer_read_then="completed")
    sent: list[bool] = []
    asked: list[tuple[Any, ...]] = []

    def stricter(*args: Any) -> str | None:
        asked.append(args)
        return "plan first" if change == "mode" else None

    async def answer(rids: list[str]) -> None:
        state = gate._RUNS_BY_THREAD[THREAD]
        stop = anyio.Event()
        registry.bind_request_stop(rids[0], stop)

        async def tap() -> None:
            sent.append(await answer_ask_question(rids[0], "Bash"))

        async with anyio.create_task_group() as tg, state.peer._lock:
            tg.start_soon(tap)
            await anyio.sleep(0.05)
            assert sent == []
            monkeypatch.setattr(arrival_mode, "_STRICTER_THAN_TURN", stricter)
            if change == "cancel":
                stop.set()

    token = set_run_channel_id(123)
    try:
        await _drive(fake, answer, stop=change is not None)
    finally:
        reset_run_channel_id(token)
    assert sent == [change is None]
    assert _steers(fake) == ([] if change else ["Bash"])
    assert change == "cancel" or asked[0][0] == 123


@pytest.mark.parametrize("change", ["mode", "cancel", None])
async def test_1850_a_steer_waiting_for_the_writer_is_judged_again(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    """As the card's answer: ``/steer <answer>`` has passed its checks, and the
    chat gets stricter (or a ``/cancel`` comes) before it is written."""
    fake = _waiting(tmp_path)
    at_writer = anyio.Event()
    steer = gate.STEER_BACKEND.steer
    left: list[list[str]] = []

    async def noted(*args: Any, **kwargs: Any) -> str:
        at_writer.set()
        return await steer(*args, **kwargs)

    monkeypatch.setattr(gate.STEER_BACKEND, "steer", noted)

    async def held(rid: str, card: int) -> Any:
        lock = gate._RUNS_BY_THREAD[THREAD].peer._lock
        taken = anyio.Event()

        async def hold() -> None:
            async with lock:
                taken.set()
                await at_writer.wait()
                await anyio.sleep(0.05)
                if change == "mode":
                    monkeypatch.setattr(
                        arrival_mode, "_STRICTER_THAN_TURN", lambda *_: "Plan first"
                    )
                elif change == "cancel":
                    monkeypatch.setitem(registry._REQUEST_TO_STOP, rid, stop)

        tg.start_soon(hold)
        await taken.wait()
        return _reply("/steer Bash")(rid, card)

    async def after(rid: str, card: int) -> Any:
        await anyio.sleep(0.3)
        left.append(_steers(fake))
        monkeypatch.setattr(arrival_mode, "_STRICTER_THAN_TURN", lambda *_: None)
        registry._REQUEST_TO_STOP.pop(rid, None)
        return _press("aq:opt:0")(rid, card)  # ends the turn

    stop = anyio.Event()
    stop.set()
    async with anyio.create_task_group() as tg:
        steps = [held, after] if change else [held]
        transport = await _chat(fake, *steps, monkeypatch=monkeypatch)
    said = [c["message"].text for c in transport.send_calls]
    assert len(fake.requests("turn/start")) == 1  # never queued as a prompt
    if change is None:
        assert _steers(fake) == ["Bash"]
        return
    assert left == [[]] and _steers(fake) == ["Python"]
    told = _STRICTER if change == "mode" else "Failed to send answers"
    assert len([t for t in said if told in t]) == 1


async def test_1850_a_looser_mode_changes_nothing_for_the_answer(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _waiting(tmp_path)
    prefs = shared_prefs_store(tmp_path / "untether.toml")
    await prefs.set_engine_override(
        123, "codex", EngineOverrides(permission_mode="safe")
    )
    await _chat(
        fake,
        _switch("/planmode off"),
        lambda rid, card: replace(_typed("Bash")(rid, card), message_id=520),
        monkeypatch=monkeypatch,
        state_dir=tmp_path,
    )
    assert _steers(fake) == ["Bash"]


@pytest.mark.parametrize(
    ("turn", "chat", "refused"),
    [
        (EngineRunOptions(permission_mode="ask"), "safe", True),
        (EngineRunOptions(permission_mode="ask"), "ask", False),
        (None, "ask", True),
        (EngineRunOptions(permission_mode="safe"), None, False),
        # An approved plan is carried out in a mode of its own.
        (_PLAN_RUN, "plan", False),
        (_PLAN_RUN, "plan-auto", False),
        (_PLAN_RUN, "safe", True),
    ],
)
async def test_1850_which_modes_hold_an_answer(
    tmp_path: Path, turn: EngineRunOptions | None, chat: str | None, refused: bool
) -> None:
    cfg, _ = _388_loop_cfg(MockRunner(engine="codex"), originator_only=False)
    cfg.runtime._config_path = tmp_path / "untether.toml"
    said: list[str | None] = []

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        prefs = shared_prefs_store(tmp_path / "untether.toml")
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode=chat)
        )
        said.append(arrival_mode.stricter_than_turn(123, None, "codex", turn, None))
        for update in ():
            yield update

    await run_main_loop(cfg, poller)
    assert (said[0] is not None) is refused


async def test_1850_two_answers_behind_a_setting_never_answer_the_next_question(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both were typed for the first question; nobody has seen the second."""
    original = ChatPrefsStore.set_followup_mode

    async def slow(self: ChatPrefsStore, *args: Any, **kwargs: Any) -> None:
        await anyio.sleep(0.3)
        await original(self, *args, **kwargs)

    monkeypatch.setattr(ChatPrefsStore, "set_followup_mode", slow)
    fake = _waiting(tmp_path, _async_item([_QUESTIONS[0], {"title": "File name?"}]))
    seen: list[Any] = []

    async def look(rid: str, _card: int) -> Any:
        await anyio.sleep(0.6)
        flow = questions.get_ask_question_flow_by_id(rid)
        assert flow is not None
        seen.append((dict(flow.answers), flow.current_index))
        return _388_msg("/cancel", 1, message_id=530)

    transport = await _chat(
        fake,
        _switch("/queue"),
        lambda *_: _388_msg("Bash", 1, message_id=520),
        lambda *_: _388_msg("or Python", 1, message_id=521),
        look,
        monkeypatch=monkeypatch,
        pause=False,
        state_dir=tmp_path,
    )
    assert seen == [({_TITLE: "Bash"}, 1)]
    assert _steers(fake) == []
    (held,) = [
        c for c in transport.send_calls if "That's a new question" in c["message"].text
    ]
    assert held["options"].reply_to.message_id == 521


@pytest.mark.parametrize("command", ["/cancel", "/new"])
@pytest.mark.parametrize("how", ["typed", "reply", "other", "steer", "unseen"])
async def test_a_prompt_right_after_a_cancel_is_a_prompt(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    how: str,
) -> None:
    """Codex takes seconds to end the turn (here it never does), and the
    question was open till then: the prompt went to it and was lost. #1917:
    also when the question hasn't been shown yet."""
    monkeypatch.setattr(gate, "_live_settings", lambda: (True, 0.3, 14400.0))
    monkeypatch.setattr(gate, "_INTERRUPT_BOUND_S", 1.0)
    fake = _waiting(tmp_path, ignore_interrupt=True)
    taps: list[str | None] = []

    def cancel(_rid: str, _card: int) -> Any:
        return _388_msg(command, 1, message_id=501)

    def prompt(rid: str, card: int) -> Any:
        # The next process answers at once.
        (fake.dir / "scenario.json").write_text(json.dumps({"thread_id": THREAD}))
        taps.append(AskQuestionCommand.early_answer_toast(f"opt:1:q0:{rid}"))
        text = "/steer Name a bird" if how == "steer" else "Name a bird"
        made = _reply(text) if how == "reply" else _typed(text)
        return replace(made(rid, card), message_id=502)

    steps = [cancel, prompt]
    if how == "other":
        steps.insert(0, _press("aq:other"))
    transport = await _chat(
        fake, *steps, monkeypatch=monkeypatch, live=True, shown=how != "unseen"
    )
    texts = [c["message"].text for c in transport.send_calls]
    assert not any("Failed to send answers" in t for t in texts)
    assert not any("That's a new question" in t for t in texts)
    assert taps == ["No longer needed"] and _steers(fake) == []
    asked = [p["input"][0]["text"] for p in fake.requests("turn/start")]
    assert len(asked) == 2 and asked[1].endswith("Name a bird")
    assert not [r for r in questions.open_ask_requests(123) if r.startswith("cx_")]
