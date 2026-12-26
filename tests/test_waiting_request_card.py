"""#1816 / #1823: the request a card's buttons answer is always on the card, whole.

Real runners build the cards (Claude's translator, Codex's ``build_card``,
Antigravity's ``card_title``); the Telegram presenter draws them.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.test_claude_control import _929_request, _make_state_with_session
from untether.antigravity import gate_policy
from untether.interactive.questions import (
    AskQuestionState,
    format_question_message,
    get_question_option_buttons,
)
from untether.markdown import ANSWERING_MARK, MarkdownFormatter
from untether.model import Action, ActionEvent, ResumeToken
from untether.progress import (
    ProgressTracker,
    close_open_actions,
    keyboard_action,
)
from untether.runners.claude import translate_claude_event
from untether.runners.codex_approvals import COMMAND_APPROVAL, build_card
from untether.schemas import codex_app_server as cas
from untether.telegram.bridge import TelegramPresenter


def utf16_len(text: str) -> int:
    """As Telegram counts, on its own: not with the function under test."""
    return len(text.encode("utf-16-le")) // 2


LONG_QUESTION = "Which way should the sync go? " + "It matters because. " * 40 + "END?"
COMMAND = "make clean && make all TAG=v9"


def _started(
    action_id: str, title: str, buttons: Any = None, **detail: Any
) -> ActionEvent:
    if buttons is not None:
        detail |= {"request_id": action_id, "inline_keyboard": {"buttons": buttons}}
    return ActionEvent(
        engine="claude",
        action=Action(id=action_id, kind="warning", title=title, detail=detail),
        phase="started",
    )


def _done(action_id: str, title: str, kind: Any = "command") -> ActionEvent:
    return ActionEvent(
        engine="claude",
        action=Action(id=action_id, kind=kind, title=title, detail={}),
        phase="completed",
        ok=True,
    )


def _claude_card(rid: str, **request: Any) -> ActionEvent:
    state, factory = _make_state_with_session(f"sess-{rid}")
    state.requested_permission_mode = "auto"
    state.effective_permission_mode = "auto"
    events = translate_claude_event(
        _929_request(rid, **request), title="claude", state=state, factory=factory
    )
    event = events[0]
    assert isinstance(event, ActionEvent)
    return event


def _codex_card(rid: str, command: str = COMMAND) -> ActionEvent:
    params = cas.decode_request(
        COMMAND_APPROVAL,
        {"threadId": "t", "turnId": "u", "itemId": "i", "command": command},
    )
    card = build_card(
        rid,
        COMMAND_APPROVAL,
        params,
        subagent=False,
        file_changes=None,
        diff_preview=None,
    )
    return _started(rid, card.title, card.buttons, line_breaks=True)


def _agy_card(rid: str, command: str = COMMAND) -> ActionEvent:
    title = gate_policy.card_title(
        "run_command",
        {"CommandLine": command},
        gate_policy.Verdict(False, "tool"),
        root=Path("/p"),
    )
    buttons = [
        [
            {"text": "✅ Approve", "callback_data": f"ia:approve:{rid}"},
            {"text": "❌ Deny", "callback_data": f"ia:deny:{rid}"},
        ]
    ]
    return _started(rid, title, buttons, line_breaks=True)


def _question(rid: str, text: str = LONG_QUESTION) -> ActionEvent:
    flow = AskQuestionState(
        request_id=rid,
        channel_id=1,
        questions=[{"question": text, "options": [{"label": "A"}, {"label": "B"}]}],
    )
    return _started(
        rid,
        format_question_message(flow),
        get_question_option_buttons(flow),
        ask_flow=True,
        ask_question=text,
        literal_title=True,
        line_breaks=True,
    )


CARDS: dict[str, tuple[Any, str]] = {
    "claude_auto": (lambda rid: _claude_card(rid, command=COMMAND), COMMAND),
    "codex": (_codex_card, COMMAND),
    "agy": (_agy_card, COMMAND),
    "question": (_question, "END?"),
}


def _render(
    events: list[ActionEvent],
    *,
    clock: float = 0.0,
    now: float | None = None,
    background: str | None = None,
    **fmt: Any,
) -> Any:
    tracker = ProgressTracker(engine="claude", clock=lambda: clock)
    for event in events:
        assert tracker.note_event(event)
    state = replace(tracker.snapshot(context_line="`dir: proj`"), background=background)
    presenter = TelegramPresenter(formatter=MarkdownFormatter(**fmt))
    return presenter.render_progress(state, elapsed_s=1.0, now=now)


def _data(message: Any) -> list[str]:
    rows = message.extra["reply_markup"]["inline_keyboard"]
    return [b["callback_data"] for row in rows for b in row]


@pytest.mark.parametrize("later", [0, 4, 5, 30])
@pytest.mark.parametrize("kind", CARDS)
@pytest.mark.parametrize(
    "fmt",
    [{}, {"max_actions": 0}, {"verbosity": "verbose"}],
    ids=["compact", "max0", "verbose"],
)
def test_1816_the_request_stays_with_its_buttons(
    kind: str, later: int, fmt: dict[str, Any]
) -> None:
    make, shown = CARDS[kind]
    rows = [_done(f"c{n}", f"echo {n}") for n in range(later)]
    message = _render([make("r1"), *rows], **fmt)
    assert any("r1" in d for d in _data(message))
    assert shown in message.text
    if later and fmt.get("max_actions") != 0:
        assert f"echo {later - 1}" in message.text


@pytest.mark.parametrize("kind", CARDS)
def test_1816_with_two_waiting_the_answered_one_is_drawn_and_marked(kind: str) -> None:
    make, shown = CARDS[kind]
    rows = [_done(f"c{n}", f"echo {n}") for n in range(6)]
    message = _render([make("r1"), *rows, _codex_card("r2", "curl example.com")])
    assert all("r2" not in d for d in _data(message))
    marked = [
        line for line in message.text.splitlines() if line.startswith(ANSWERING_MARK)
    ]
    assert len(marked) == 1
    assert message.text.index(ANSWERING_MARK) < message.text.index(shown)
    assert message.text.index(shown) < message.text.index("curl example.com")


def test_1823_long_other_rows_make_room_for_the_request() -> None:
    """Oldest go first, and the card says how many."""
    before = [_done(f"o{n}", f"OLD{n} " + "x" * 280) for n in range(8)]
    after = [_done(f"n{n}", f"NEW{n} " + "y" * 280) for n in range(8)]
    command = "echo " + "z" * 900 + " LAST"
    message = _render(
        [*before, _codex_card("r1", command), *after],
        max_actions=50,
        background="🔄 1 background task\n" + "b" * 300,
    )
    assert " LAST" in message.text
    assert "ia:approve:r1" in _data(message)
    assert "NEW7" in message.text and "OLD0" not in message.text
    assert "left out" in message.text
    assert utf16_len(message.text) <= 4096


def test_1823_another_waiting_request_shrinks_to_its_first_line() -> None:
    long = "echo " + "x" * 950
    message = _render([_agy_card("r1", long + " ONE"), _codex_card("r2", long * 3)])
    assert " ONE" in message.text
    assert "ia:approve:r1" in _data(message)
    many = _render(
        [_agy_card("r1", long + " ONE"), *(_codex_card(f"q{n}", long) for n in "1234")]
    )
    assert " ONE" in many.text and "ia:approve:r1" in _data(many)
    assert many.text.count("[codex] - Run command") == 4


@pytest.mark.parametrize("fill", ["x", "漢", "🔥"], ids=["ascii", "cjk", "emoji"])
@pytest.mark.parametrize("size", [1500, 3000, 6000])
def test_1823_a_request_that_cannot_fit_says_so_and_offers_no_approve(
    fill: str, size: int
) -> None:
    buttons = [
        [
            {"text": "a", "callback_data": "ia:approve:r1"},
            {"text": "d", "callback_data": "ia:deny:r1"},
        ],
        [{"text": "s", "callback_data": "ia:session:r1"}],
        [{"text": "w", "callback_data": "ia:always:r1"}],
        [{"text": "x", "callback_data": "ia:stop:r1"}],
    ]
    event = _started("r1", f"Head\n```\n{fill * size}\n```\nTAIL", buttons)
    message = _render([event, _done("c", "echo later")])
    assert utf16_len(message.text) <= 4096
    whole = "TAIL" in message.text
    assert whole == (utf16_len(fill * size) < 3400)
    offered = {d.split(":")[1] for d in _data(message)}
    if whole:
        assert {"approve", "session", "always", "deny", "stop"} <= offered
    else:
        assert offered == {"deny", "stop", "cancel"}
        assert "Too long to show in full" in message.text


def test_1823_the_long_running_tail_never_costs_the_approve_button() -> None:
    """A row that fits only without its "· 3m 47s" tail keeps its buttons."""
    buttons = _codex_card("r1").action.detail["inline_keyboard"]["buttons"]
    for size in range(3380, 3520, 7):
        event = _started("r1", "Head\n" + "x" * size, buttons)
        early = _data(_render([event], clock=1.0, now=2.0))
        late = _data(_render([event], clock=1.0, now=500.0))
        assert early == late


def test_1823_a_card_with_nothing_waiting_is_cut_as_before() -> None:
    message = _render([_started("p", "Plan\n" + "x" * 4000)])
    assert "xxx…" in message.text
    assert _data(message) == ["untether:cancel"]


def test_1816_the_reason_reads_on_its_own_line() -> None:
    event = _claude_card("r1", command=COMMAND, reason_type="classifier")
    lines = _render([event]).text.splitlines()
    assert lines[2].startswith("▸ Claude's auto mode needs your OK - tool: Bash")
    assert (
        lines[3] == "Reason: auto mode's check didn't clear this, so it's asking you."
    )
    assert lines[4] == f"$ {COMMAND}"


def _push(event: ActionEvent, engine: str = "claude") -> str:
    from untether.runner_bridge import ProgressEdits

    tracker = ProgressTracker(engine=engine)
    tracker.note_event(event)
    edits = object.__new__(ProgressEdits)
    edits.tracker = tracker
    return edits._approval_notify_text(keyboard_action(tracker.snapshot().actions))


def test_1816_the_push_names_the_request_and_masks_secrets() -> None:
    key = "sk-ant-api03-" + "a1B2" * 10
    base = "Action required — approval needed"
    # Claude: the tool only, as its parameters are cut short on the heading.
    claude = _claude_card("r", command=f"export KEY={key}; run")
    assert _push(claude) == f"{base}: Bash"
    mcp = _claude_card("r", tool_name="mcp__crm__delete_contact", id="7")
    assert _push(mcp) == f"{base}: mcp__crm__delete_contact"
    assert _push(_codex_card("r"), "codex") == f"{base}: Run command"
    assert _push(_agy_card("r"), "antigravity") == f"{base}: shell command"
    question = _question("r", f"Use *{key}* or a new one for *prod*? " + "x" * 200)
    detail = {**question.action.detail, "ask_question": "Use"}
    question = replace(question, action=replace(question.action, detail=detail))
    push = _push(question, "codex")
    assert push.startswith("Question from Codex: Use ")
    assert key[:20] not in push and "for *prod*?" in push and len(push) <= 130
    # A row with nothing to name keeps the plain text.
    assert _push(_started("r", "📋 Plan outline (see above)", [[]])) == base


_VALUE = "hunter2-Zq81xW"
_MARKED_UP = [
    f"**password**: {_VALUE}",
    f"**token:** {_VALUE}",
    f"API\\_KEY={_VALUE}",
    f"__secret__: {_VALUE}",
    f"`api_key`: {_VALUE}",
    f"pass**word**: {_VALUE}",
    f"token`: {_VALUE}` and x`sk-ant-api03-{_VALUE * 3}`",
]


@pytest.mark.parametrize("text", _MARKED_UP)
def test_1816_markdown_never_hides_a_secret_from_the_mask(text: str) -> None:
    """In the push, the reminder's question and every card's reason line."""
    from untether.interactive.preview import plain_reason
    from untether.telegram.render import markdown_to_plain

    question = _question("r", f"Rotate {text} on *prod* now?")
    detail = {**question.action.detail, "ask_question": question.action.title}
    question = replace(question, action=replace(question.action, detail=detail))
    push = _push(question)
    assert _VALUE not in push and "[secret]" in push
    assert "Rotate" in push and push.endswith("now?")

    assert _VALUE not in plain_reason(f"blocked: {text} was read")
    card = _claude_card("r", command=COMMAND, reason=f"blocked: {text} was read")
    assert _VALUE not in card.action.title and _VALUE not in str(card.action.detail)
    assert "was read" in markdown_to_plain(card.action.title)
    # The command itself is what Approve runs: shown as it is (#1774).
    assert text in _claude_card("r", command=text).action.title


def test_1816_a_long_key_across_the_cut_is_masked_first() -> None:
    from untether.interactive.preview import plain_reason

    key = "sk-ant-api03-" + "a1B2" * 40
    question = _question("r", "x" * 70 + f" use {key} or not?")
    detail = {**question.action.detail, "ask_question": "x"}
    question = replace(question, action=replace(question.action, detail=detail))
    push = _push(question)
    assert "sk-ant" not in push and "a1B2" not in push and "[secret]" in push
    reason = plain_reason("y" * 590 + f" {key} tail")
    assert "sk-ant" not in reason and "a1B2" not in reason


def test_1816_masking_keeps_ordinary_markup() -> None:
    from untether.interactive.preview import plain_reason

    assert (
        plain_reason("rule `Bash(rm *)` in my_file") == "rule `Bash(rm *)` in my_file"
    )


def test_1823_emoji_and_cjk_are_counted_as_telegram_does() -> None:
    """1,750 emoji are 3,500 units: over the body limit with anything else."""
    from untether.markdown import cut_utf16
    from untether.markdown import utf16_len as counted

    for text in ("abc", "漢字", "🔥🔥", "a🔥漢"):
        assert counted(text) == utf16_len(text)
    assert cut_utf16("🔥🔥", 3) == "🔥"
    buttons = _codex_card("r1").action.detail["inline_keyboard"]["buttons"]
    message = _render([_started("r1", "Head\n" + "🔥" * 1900, buttons)])
    assert utf16_len(message.text) <= 4096
    assert "Too long to show in full" in message.text
    assert not any(":approve:" in d for d in _data(message))


@pytest.mark.parametrize(
    "text",
    [
        "sk-ant-api03-" + "a1B" * 9 + "*" + "2a1B" * 9 + "*",
        "pass\u200bword: " + _VALUE,
        "x`sk-ant-api03-" + "a1B2" * 10 + "`",
    ],
    ids=["split-key", "zero-width", "joined-to-a-word"],
)
def test_1816_a_split_key_is_never_half_masked(text: str) -> None:
    from untether.interactive.preview import plain_reason

    question = _question("r", f"Use {text} ok?")
    detail = {**question.action.detail, "ask_question": "x"}
    question = replace(question, action=replace(question.action, detail=detail))
    for shown in (_push(question), plain_reason(f"blocked: {text} end")):
        assert "[secret]" in shown
        assert "a1B" not in shown and _VALUE not in shown


_GHP = "ghp_" + "a1B2c3D4e5" * 4
_IN_A_QUESTION = [
    (f"Rotate {_GHP} now?", _GHP[4:20]),
    ("Is GROQ_API_KEY=gskfake12345 the old one?", "gskfake12345"),
    ("Open https://host.example/cb?code=abc123xyz now?", "abc123xyz"),
]


@pytest.mark.parametrize(("text", "secret"), _IN_A_QUESTION)
def test_1816_a_question_is_masked_wherever_its_title_goes(
    text: str, secret: str
) -> None:
    """The title keeps the agent's own text: escaped for the card, the patterns
    would no longer know ``GROQ\\_API\\_KEY=``."""
    from untether import runner_bridge as rb
    from untether.telegram.commands import export
    from untether.telegram.render import markdown_to_plain

    event = _question("r1", text)
    resume = ResumeToken(engine="codex", value="s-1816")
    export._SESSION_HISTORY.clear()
    rb._record_export_event(event, resume, channel_id=1)
    ((_, events, _),) = export._SESSION_HISTORY.values()
    usage = None
    sinks = {
        "export md": export._format_export_markdown("s-1816", events, usage),
        "export json": export._format_export_json("s-1816", events, usage),
    }
    export._SESSION_HISTORY.clear()

    tracker = ProgressTracker(engine="codex")
    tracker.note_event(event)
    edits = object.__new__(rb.ProgressEdits)
    edits.tracker = tracker
    sinks["last action"] = edits._last_action_display() or ""
    sinks["reminder"] = edits._ask_question_text("r1") or ""
    sinks["push"] = _push(event, "codex")
    formatter = MarkdownFormatter()
    done = close_open_actions(tracker.snapshot())
    parts = formatter.render_progress_parts(done, elapsed_s=0)
    sinks["finished row"] = markdown_to_plain(parts.body or "")
    for name, shown in sinks.items():
        assert secret not in shown, name
        assert "[secret]" in shown or "[REDACTED]" in shown, name
    # The waiting card itself shows the question as it is (#1774).
    assert text in _render([event]).text


def test_1823_the_left_out_line_shows_whenever_it_fits() -> None:
    from untether.markdown import HARD_BREAK

    formatter = MarkdownFormatter()
    for size in range(3300, 3501):
        tracker = ProgressTracker(engine="claude")
        for event in (
            _done("c", "echo " + "y" * 200),
            _started(
                "r1",
                "x" * size,
                _codex_card("r1").action.detail["inline_keyboard"]["buttons"],
            ),
        ):
            tracker.note_event(event)
        body, _cut = formatter._format_body(tracker.snapshot(), now=None, units=3500)
        assert body is not None
        notice = "…(1 other row left out)" + HARD_BREAK
        assert utf16_len(body) <= 3500
        if "yyy" not in body and notice not in body:
            assert utf16_len(notice + body) > 3500, size
