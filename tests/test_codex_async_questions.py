"""Codex's async questions on the app-server transport (#1688).

From codex-cli 0.177 a Plan mode question can come through the model tool
``request_user_input_async``: Codex answers the tool ``{"accepted": true}`` at
once and sends the question as an ``agentMessage`` item with ``delivery:
"async"`` and ``questions: [{title, options}]`` (its ``text`` is the title and
``- option`` lines). No ``item/tool/requestUserInput`` request comes, and the
reply "arrives asynchronously as a new user message" (the tool's contract).

Untether keeps the question text in the final (a later ``final_answer``
message must not hide it) and, for one question with options in an attended
run, posts option buttons after the final on the plan card's store and
callback (``agy_plan:a<i>:<id>``). A tap resumes the thread with the option
as the next message. The blocking ``requestUserInput`` path is unchanged
(``tests/test_codex_questions.py``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests import test_codex_app_server_runner as _rt
from tests.test_antigravity_plan import _ctx, _Executor
from tests.test_codex_app_server_runner import THREAD, Fake, _completed, _run, _runner
from untether.model import ActionEvent, ResumeToken
from untether.runner import RETIRED_CARDS_KEY, review_card
from untether.runners import codex_app_server as gate
from untether.runners.run_options import EngineRunOptions
from untether.schemas import codex_app_server as cas
from untether.telegram.approval_originator import callback_originator_mismatch
from untether.telegram.commands.antigravity_plan import AntigravityPlanCommand
from untether.utils import antigravity_plan as plan_mod

project = _rt.project
gate_calls = _rt.gate_calls

_RESUME = ResumeToken(engine="codex", value=THREAD)
_PLAN = EngineRunOptions(permission_mode="plan")
_TITLE = "Which language would you like for the greeting script?"
# As codex-cli 0.177.4 sent it (issue #1688, thread 01a2924a-…).
_QUESTIONS = [{"title": _TITLE, "options": ["Python", "Bash"]}]
_AFTER = "Please choose Python or Bash above; I'll base the plan on your answer."


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    gate._PLAN_THREADS.clear()
    gate._RUNS_BY_THREAD.clear()
    plan_mod._reset_for_tests()
    yield
    gate._PLAN_THREADS.clear()
    gate._RUNS_BY_THREAD.clear()
    plan_mod._reset_for_tests()


def _async_item(questions: list[dict[str, Any]] = _QUESTIONS) -> dict[str, Any]:
    text = "\n\n".join(
        "\n".join([q["title"], *(f"- {o}" for o in q.get("options") or [])])
        for q in questions
    )
    return {
        "method": "item/completed",
        "params": {
            "threadId": THREAD,
            "turnId": "turn-1",
            "item": {
                "type": "agentMessage",
                "id": "call_1",
                "text": text,
                "phase": "final_answer",
                "delivery": "async",
                "questions": questions,
            },
        },
    }


async def _ask_run(
    tmp_path: Path,
    name: str = "ask",
    *,
    questions: list[dict[str, Any]] = _QUESTIONS,
    messages: list[list[str]] | None = None,
    options: EngineRunOptions = _PLAN,
) -> Any:
    (tmp_path / name).mkdir()
    fake = Fake(
        tmp_path / name,
        notifications=[_async_item(questions)],
        messages=[[_AFTER, "final_answer"]] if messages is None else messages,
    )
    return _completed(await _run(_runner(fake), options=options))


def test_schema_reads_delivery_and_questions() -> None:
    item = cas.decode_thread_item(_async_item()["params"]["item"])
    assert isinstance(item, cas.AgentMessageItem)
    assert item.delivery == "async"
    assert item.questions == _QUESTIONS


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_question_arriving_during_a_repaint_retires_if_it_lands_late(
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
) -> None:
    from tests.test_exec_bridge import FakeTransport, _KeyboardPresenter, _make_edits

    runner = _rt._bare_runner()
    state = _rt._app_state(runner)
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())

    async def during_debounce(delay: float) -> None:
        item = _async_item([{"title": "🌏" * 3000}])
        for event in _rt._translate(runner, state, **item):
            await edits.on_event(event)
        edits.signal_send.close()

    async def late_send(**kwargs: Any) -> Any:
        if cancelled:
            await edits.delete_ephemeral()  # /cancel without a CompletedEvent
        else:
            await edits.stop_repaints()
        return await FakeTransport.send(transport, **kwargs)

    edits._sleep = during_debounce
    edits._has_rendered = True
    edits._min_render_interval = 1.0
    monkeypatch.setattr(transport, "send", late_send)
    for event in _rt._translate(runner, state, **_rt._cmd_started()):
        await edits.on_event(event)
    with anyio.fail_after(3):
        await edits.run()
    (push,) = transport.send_calls
    assert push["ref"] in transport.delete_calls
    text = push["message"].text
    assert "/steer" in text
    assert len(text.encode("utf-16-le")) <= 4096 * 2


@pytest.mark.anyio
async def test_late_question_delete_outlives_the_send_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_exec_bridge import FakeTransport, _KeyboardPresenter, _make_edits
    from untether import runner_bridge as bridge
    from untether.transport import MessageRef

    class LateTransport(FakeTransport):
        async def send(self, **kwargs: Any) -> MessageRef:
            ref = await super().send(**kwargs)
            with anyio.CancelScope(shield=True):
                await edits.stop_repaints()
            return ref

        async def delete(self, *, ref: MessageRef) -> bool:
            # Telegram drops pending edits before it can enqueue the delete.
            await anyio.lowlevel.checkpoint()
            return await super().delete(ref=ref)

    transport = LateTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    monkeypatch.setattr(bridge, "_NOTIFY_LANDING_TIMEOUT_S", 0)
    await edits._push_async_question("Which language?")
    (push,) = transport.send_calls
    assert transport.delete_calls == [push["ref"]]


@pytest.mark.anyio
async def test_long_first_turn_retires_questions_after_the_registry_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_exec_bridge import FakeTransport, _KeyboardPresenter, _make_edits
    from untether import runner_bridge as bridge

    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    assert edits.progress_ref is not None
    anchor = edits.progress_ref.message_id
    await edits._push_async_question("Which language?")
    await edits._push_async_question("Which version?")
    # Age only this turn's notes. A live session keeps running past its first turn.
    key = (edits.channel_id, anchor)
    monkeypatch.setitem(
        bridge._EPHEMERAL_MSGS_TS, key, -bridge._REGISTRY_TTL_SECONDS - 1
    )
    bridge.sweep_stale_registries()
    await edits.delete_notes(anchor)
    assert transport.delete_calls == [call["ref"] for call in transport.send_calls]
    assert len(transport.delete_calls) == 2
    await edits.delete_ephemeral()
    assert len(transport.delete_calls) == 2


@pytest.mark.anyio
async def test_question_shown_while_codex_waits_for_a_steer(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    from tests.test_exec_bridge import FakeTransport, _KeyboardPresenter, _make_edits
    from untether.runners.run_options import apply_run_options

    fake = Fake(
        tmp_path,
        hold_turn=True,
        notifications=[_async_item(), _async_item(), _rt._cmd_started()],
        complete_after_steer=True,
    )
    pushed = anyio.Event()

    class QuestionTransport(FakeTransport):
        async def send(self, **kwargs: Any) -> Any:
            ref = await super().send(**kwargs)
            pushed.set()
            return ref

    transport = QuestionTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    events: list[Any] = []
    outcomes: list[str] = []
    shown_before_answer = False

    async def answer() -> None:
        outcomes.append(
            await gate.STEER_BACKEND.steer(THREAD, "Python", command_uuid="u1")
        )

    with apply_run_options(_PLAN), anyio.fail_after(15):
        async with anyio.create_task_group() as tg:
            tg.start_soon(edits.run)
            async for evt in _runner(fake).run("hello", _RESUME):
                events.append(evt)
                await edits.on_event(evt)
                if _rt._command_started(evt):
                    # Always release the waiting subprocess, even on a missing push.
                    with anyio.move_on_after(3):
                        await pushed.wait()
                    shown_before_answer = pushed.is_set()
                    tg.start_soon(answer)
            edits.signal_send.close()

    assert shown_before_answer
    (push,) = transport.send_calls
    assert _TITLE in push["message"].text
    assert "Python" in push["message"].text and "/steer" in push["message"].text
    assert push["options"].notify
    assert outcomes == ["steered"]
    done = _completed(events)
    assert done.answer.count(_TITLE) == 1
    assert review_card(done.usage) is not None
    await edits.delete_ephemeral()
    assert push["ref"] in transport.delete_calls


@pytest.mark.anyio
async def test_question_text_kept_and_card_posted(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    with capture_logs() as logs:
        done = await _ask_run(tmp_path)
    # Attempt 1 in #1688 lost the question: the later message won the final.
    assert done.answer == f"{_TITLE}\n- Python\n- Bash\n\n{_AFTER}"
    card = review_card(done.usage)
    assert card is not None
    assert card["text"].startswith(f"❓ Codex asked — {_TITLE}")
    labels = [b["text"] for row in card["buttons"] for b in row]
    assert labels == ["Python", "Bash"]
    datas = [b["callback_data"] for row in card["buttons"] for b in row]
    assert datas == [f"agy_plan:a0:{card['id']}", f"agy_plan:a1:{card['id']}"]
    assert all(len(d.encode()) <= 64 for d in datas)
    pending = plan_mod.peek(card["id"], None)
    assert pending is not None and pending.conversation_id == THREAD
    assert pending.engine == "codex" and pending.extra["options"] == ["Python", "Bash"]
    (log,) = [e for e in logs if e["event"] == "codex.app_server.async_question"]
    assert log["card"] is True and log["options"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize(("count", "note"), [(4, False), (6, True)])
async def test_1712_card_says_how_many_options_have_no_button(
    tmp_path: Path, project: Path, gate_calls: list[str], count: int, note: bool
) -> None:
    options = list("ABCDEF")[:count]
    with capture_logs() as logs:
        done = await _ask_run(
            tmp_path, questions=[{"title": _TITLE, "options": options}]
        )
    card = review_card(done.usage)
    assert card is not None
    assert [b["text"] for row in card["buttons"] for b in row] == list("ABCD")
    assert ("+2 more in the message above: type your answer." in card["text"]) is note
    assert f"- {options[-1]}" in done.answer  # the message above lists them all
    (log,) = [e for e in logs if e["event"] == "codex.app_server.async_question"]
    assert log["options"] == count and log["buttons"] == 4


@pytest.mark.anyio
async def test_question_only_turn_is_not_doubled(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    done = await _ask_run(tmp_path, messages=[])
    assert done.answer == f"{_TITLE}\n- Python\n- Bash"


@pytest.mark.anyio
async def test_tap_resumes_the_thread_with_the_option(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    rid = review_card((await _ask_run(tmp_path)).usage)["id"]  # type: ignore[index]
    assert AntigravityPlanCommand.early_answer_toast(f"a1:{rid}") == (
        "Sending your answer…"
    )
    executor = _Executor()
    with capture_logs() as logs:
        result = await AntigravityPlanCommand().handle(
            _ctx("a1", rid, executor=executor, channel=None, cwd=str(project))  # type: ignore[arg-type]
        )
    assert result is None
    (job,) = executor.enqueued
    assert job["prompt"] == "Bash"
    assert job["resume"] == _RESUME
    assert job["context"] is None  # the run's own context: the chat's mode
    (_ref, edited) = executor.edits[0]
    assert "✅ Sent to Codex: Bash" in edited.text
    assert edited.extra["reply_markup"] == {"inline_keyboard": []}
    decision = [e for e in logs if e["event"] == "antigravity.plan.decision"]
    assert decision[0]["decision"] == "answer"
    assert plan_mod.take_approved(THREAD) is None  # never an approval
    # A second tap is refused and changes nothing.
    again = _Executor()
    await AntigravityPlanCommand().handle(
        _ctx("a0", rid, executor=again, channel=None, cwd=str(project))  # type: ignore[arg-type]
    )
    assert again.enqueued == []


@pytest.mark.anyio
async def test_out_of_range_tap_is_refused(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    rid = review_card((await _ask_run(tmp_path)).usage)["id"]  # type: ignore[index]
    executor = _Executor()
    result = await AntigravityPlanCommand().handle(
        _ctx("a7", rid, executor=executor, channel=None, cwd=str(project))  # type: ignore[arg-type]
    )
    assert result is not None and executor.enqueued == []
    assert plan_mod.peek(rid, None).status == "pending"  # type: ignore[union-attr]


@pytest.mark.anyio
async def test_typed_reply_run_retires_the_card(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    rid = review_card((await _ask_run(tmp_path)).usage)["id"]  # type: ignore[index]
    (tmp_path / "reply").mkdir()
    fake = Fake(tmp_path / "reply", messages=[["planned", "final_answer"]])
    done = _completed(await _run(_runner(fake), resume=_RESUME, options=_PLAN))
    retired = done.usage[RETIRED_CARDS_KEY]
    assert [r["id"] for r in retired] == [rid]
    assert retired[0]["text"].startswith(f"❓ Codex asked — {_TITLE}")
    assert "No longer current" in retired[0]["text"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "questions",
    [
        [{"title": "Anything else to include?"}],  # free text
        [_QUESTIONS[0], {"title": "And the file name?", "options": ["a", "b"]}],
    ],
)
async def test_free_text_or_several_questions_no_card(
    tmp_path: Path, project: Path, gate_calls: list[str], questions: Any
) -> None:
    done = await _ask_run(tmp_path, questions=questions)
    assert review_card(done.usage) is None
    for q in questions:
        assert q["title"] in done.answer  # answered by a typed reply


@pytest.mark.anyio
@pytest.mark.parametrize(
    "options",
    [
        EngineRunOptions(permission_mode="plan", unattended_trigger="cron:nightly"),
        EngineRunOptions(permission_mode="plan", ask_questions=False),
    ],
)
async def test_no_card_when_nobody_can_tap_or_ask_off(
    tmp_path: Path, project: Path, gate_calls: list[str], options: EngineRunOptions
) -> None:
    fake = Fake(tmp_path, notifications=[_async_item()])
    events = await _run(_runner(fake), options=options)
    done = _completed(events)
    assert not any(
        isinstance(e, ActionEvent) and e.action.detail.get("async_question")
        for e in events
    )
    assert review_card(done.usage) is None
    assert _TITLE in done.answer


def test_originator_check_reads_the_answer_callback() -> None:
    plan = plan_mod.register(
        conversation_id=THREAD,
        name=_TITLE,
        channel_id=1,
        thread_id=None,
        context=None,
        cwd=None,
        originator=111,
        engine="codex",
    )
    plan.extra["options"] = ["Python", "Bash"]
    args = f"a0:{plan.request_id}"
    assert callback_originator_mismatch("agy_plan", args, 1, 222) == (
        plan.request_id,
        111,
    )
    assert callback_originator_mismatch("agy_plan", args, 1, 111) is None
