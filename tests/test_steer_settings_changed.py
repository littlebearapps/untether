"""#1824, #1805: a message sent after a settings change never runs in the turn
that started with the old settings, and doesn't wait for the idle close."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anyio
import pytest

from tests.telegram_fakes import FakeTransport
from untether import live_sessions
from untether import runner_bridge as rb
from untether.antigravity import gate_plugin, gate_server
from untether.antigravity import live as agy_live
from untether.events import EventFactory
from untether.live_followup import inject_live_followup
from untether.model import ResumeToken
from untether.runners import claude as claude_mod
from untether.runners import codex_app_server as codex_mod
from untether.runners.claude import ClaudeStreamState, LiveSession
from untether.runners.run_options import EngineRunOptions, steer_options_match
from untether.scheduler import ThreadJob, ThreadScheduler
from untether.telegram import steer as steer_mod
from untether.telegram.steer import STEERED_ACK, fallback_notice, maybe_steer
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio

CHAT = 123
SID = "c752bf1f-9d83-49ad-8a16-e3ae862e6afb"
OLD = EngineRunOptions(permission_mode="auto", model="m1", reasoning="low")
HERE = Path("/srv/proj-a")


class _Running:
    """The session's own run, in the middle of a turn."""

    def __init__(self, engine: str) -> None:
        self.done = anyio.Event()
        self.edits = None
        self.engine = engine
        self.resume = ResumeToken(engine=engine, value=SID)


class _Target:
    """One engine's running turn and what was written into it."""

    def __init__(self, engine: str) -> None:
        self.engine = engine
        self.written: list[str] = []


@pytest.fixture(params=["claude", "codex", "codex-per-run", "antigravity"])
def target(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Target:
    return _install(request.param, monkeypatch)


def _install(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    options: EngineRunOptions | None = OLD,
) -> _Target:
    out = _Target(kind.split("-")[0])
    if kind == "claude":
        state = ClaudeStreamState()
        state.live_mode = state.turn_open = True
        state.spawn_run_options, state.spawn_cwd = options, HERE

        class _Pipe:
            async def send(self, data: bytes) -> None:
                out.written.append(data.decode())

        monkeypatch.setitem(
            claude_mod._LIVE_SESSIONS,
            SID,
            LiveSession(session_id=SID, state=state, stdin=_Pipe()),
        )
        monkeypatch.setitem(claude_mod._SESSION_STDIN, SID, _Pipe())
    elif out.engine == "codex":
        run = codex_mod.AppServerRunState(factory=EventFactory("codex"))
        run.live_mode = kind == "codex"
        run.thread_id, run.turn_id, run.turn_open = SID, "turn-1", True
        run.spawn_options, run.spawn_cwd = options, HERE
        run.peer = MagicMock(closed_reason=None)
        monkeypatch.setattr(codex_mod, "APP_SERVER_ACTIVE", True)
        monkeypatch.setitem(codex_mod._RUNS_BY_THREAD, SID, run)

        async def steer(_sid: str, text: str, **_: Any) -> str:
            out.written.append(text)
            return "steered"

        monkeypatch.setattr(codex_mod.STEER_BACKEND, "steer", steer)
    else:
        gate = gate_server.GateRun(config_path=None, factory=EventFactory("agy"))
        gate.run_options, gate.run_cwd = options, HERE
        gate.config_settings = (None, ("same",))
        gate.set_conversation(SID)
        monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        monkeypatch.setattr(agy_live, "_toml_mode", lambda: None)
        monkeypatch.setattr(
            gate, "queue_steer", lambda text, _uuid: out.written.append(text) or True
        )
    return out


@pytest.fixture(autouse=True)
def _cleanup():
    gate_server._reset_for_tests()
    steer_mod._NOTICED.clear()
    rb._FOLLOWUP_ANCHORS.clear()  # another file's test may leave some
    yield
    gate_server._reset_for_tests()
    rb._FOLLOWUP_ANCHORS.clear()
    rb._FOLLOWUP_IN_FLIGHT.clear()
    steer_mod._NOTICED.clear()


async def _send(
    target: _Target,
    options: EngineRunOptions | None,
    *,
    cwd: Path = HERE,
    override: str | None = None,
    text: str = "write the file",
) -> tuple[bool, list[str]]:
    cfg = MagicMock()
    cfg.followup_mode = "steer"
    cfg.exec_cfg.transport = FakeTransport()

    async def run_options(_token: ResumeToken) -> object:
        return options

    async def run_cwd() -> Path:
        return cwd

    ok = await maybe_steer(
        cfg,
        chat_id=CHAT,
        user_msg_id=42,
        thread_id=None,
        topic_thread_id=None,
        prompt_text=text,
        engine=target.engine,
        resume_token=ResumeToken(engine=target.engine, value=SID),
        override=override,
        running_tasks={
            MessageRef(channel_id=CHAT, message_id=9): _Running(target.engine)
        },
        chat_prefs=None,
        topic_store=None,
        run_options=run_options,
        run_cwd=run_cwd,
    )
    return ok, [c["message"].text for c in cfg.exec_cfg.transport.send_calls]


CHANGES = [
    EngineRunOptions(permission_mode="plan", model="m1", reasoning="low"),
    EngineRunOptions(permission_mode="auto", model="m2", reasoning="low"),
    EngineRunOptions(permission_mode="auto", model="m1", reasoning="high"),
    None,
]


@pytest.mark.parametrize("changed", CHANGES)
@pytest.mark.parametrize("override", [None, "steer"])
async def test_1824_changed_settings_never_join_the_running_turn(
    target: _Target, changed: EngineRunOptions | None, override: str | None
) -> None:
    ok, texts = await _send(target, changed, override=override)
    assert ok is False  # the caller queues it
    assert target.written == []
    assert texts == [fallback_notice("options_changed", target.engine)]
    assert "queued" in texts[0] and "Settings changed" in texts[0]
    assert rb._FOLLOWUP_ANCHORS == {}


@pytest.mark.parametrize("override", [None, "steer"])
async def test_1824_unchanged_settings_still_steer(
    target: _Target, override: str | None
) -> None:
    same = EngineRunOptions(permission_mode="auto", model="m1", reasoning="low")
    ok, texts = await _send(target, same, override=override)
    assert ok is True
    assert len(target.written) == 1 and "write the file" in target.written[0]
    assert texts == [STEERED_ACK]


async def test_1824_another_project_never_joins_the_running_turn(
    target: _Target,
) -> None:
    ok, texts = await _send(target, OLD, cwd=Path("/srv/proj-b"))
    assert ok is False and target.written == []
    assert texts == [fallback_notice("options_changed", target.engine)]


@pytest.mark.parametrize("kind", ["claude", "codex-per-run", "antigravity"])
async def test_1824_a_triggers_own_options_are_compared_on_mode_only(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cron = EngineRunOptions(
        permission_mode="auto", model="cron-model", unattended_trigger="cron:c1"
    )
    target = _install(kind, monkeypatch, cron)
    ok, _ = await _send(target, OLD)
    assert ok is True and len(target.written) == 1
    ok, _ = await _send(target, EngineRunOptions(permission_mode="plan"))
    assert ok is False and len(target.written) == 1


async def test_1824_a_message_in_a_plan_chat_never_joins_the_approved_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approved run has a mode of its own; the chat is still in Plan first."""
    approved = EngineRunOptions(
        permission_mode="workspace", trigger_permission_mode="workspace"
    )
    target = _install("antigravity", monkeypatch, approved)
    ok, _ = await _send(target, EngineRunOptions(permission_mode="plan"))
    assert ok is False and target.written == []
    ok, _ = await _send(target, EngineRunOptions(permission_mode="workspace"))
    assert ok is True


async def test_1824_agy_config_reload_mid_turn_queues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _install("antigravity", monkeypatch)
    monkeypatch.setattr(agy_live, "_toml_mode", lambda: "plan")
    ok, _ = await _send(target, OLD)
    assert ok is False and target.written == []


def test_1824_options_match_handles_a_chat_with_no_options() -> None:
    assert steer_options_match(None, None)
    assert not steer_options_match(None, EngineRunOptions(permission_mode="plan"))
    cron = EngineRunOptions(unattended_trigger="cron:c1")
    assert steer_options_match(cron, None)


# ── #1805: the queued message starts when the old turn ends ─────────────────


def _job(text: str = "TWO") -> ThreadJob:
    return ThreadJob(
        chat_id=CHAT,
        user_msg_id=5,
        text=text,
        resume_token=ResumeToken(engine="claude", value=SID),
        progress_ref=MessageRef(channel_id=CHAT, message_id=50),
    )


async def test_1805_settings_change_closes_a_process_the_worker_did_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat's first run started outside the queue, so the queue's worker
    never ran the pump: the message waited for the 60 s idle close."""
    target = _install("claude", monkeypatch)
    live = live_sessions.live_backend("claude").get(SID)  # type: ignore[union-attr]
    exited = anyio.Event()

    async def aclose() -> None:
        exited.set()  # the CLI exits once its stdin closes

    live.stdin.aclose = aclose
    ran: list[str] = []

    async def run_job(job: ThreadJob) -> None:
        assert exited.is_set()  # never beside the old process
        ran.append(job.text)

    async def options_for(_job: ThreadJob) -> object:
        return EngineRunOptions(permission_mode="plan")

    async def inject(job: ThreadJob, **kwargs: Any) -> bool:
        return await inject_live_followup(job, options_for=options_for, **kwargs)

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        sched._live_pump_interval_s = 0.01
        await sched.note_thread_known(_job().resume_token, exited)
        await sched.enqueue(_job())
        await anyio.sleep(0.1)
        # Mid-turn: neither cut off nor written into, and still cancellable.
        assert ran == [] and not exited.is_set() and target.written == []
        assert sched.queued_for_chat(CHAT) and sched.has_unstarted(_job().resume_token)
        live.state.completed_turns, live.state.turn_open = 1, False
        with anyio.fail_after(5):
            while not ran:
                await anyio.sleep(0.01)
    assert ran == ["TWO"] and target.written == []
    assert live.state.live_close_reason == "options_changed"
    assert not sched.queued_for_chat(CHAT)


@pytest.mark.parametrize("pause", [0.0, 0.005, 0.03])
async def test_1805_cancel_drops_the_message_at_any_point_of_the_wait(
    pause: float,
) -> None:
    ran: list[str] = []
    offers = 0
    exited = anyio.Event()

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)

    async def inject(_job: ThreadJob, **_: Any) -> bool:
        nonlocal offers
        offers += 1
        await anyio.lowlevel.checkpoint()
        return False

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        sched._live_pump_interval_s = 0.002
        await sched.note_thread_known(_job().resume_token, exited)
        await sched.enqueue(_job())
        await anyio.sleep(pause)
        assert await sched.cancel_queued(CHAT, 50) is not None
        seen = offers
        await anyio.sleep(0.02)
        assert offers <= seen + 1  # no longer offered
        exited.set()
    assert ran == [] and not sched.queued_for_chat(CHAT)


async def test_a_queued_message_counts_as_unstarted_until_its_run_begins() -> None:
    """#1822: no step in between where it is neither, which would let a plan
    card be approved ahead of it."""
    started = False
    gaps: list[str] = []
    token = _job().resume_token
    exited = anyio.Event()

    async def run_job(_job: ThreadJob) -> None:
        nonlocal started
        started = True
        assert not sched.has_unstarted(token)

    async def inject(_job: ThreadJob, **_: Any) -> bool:
        await anyio.lowlevel.checkpoint()
        return False

    async def watch() -> None:
        while not started:
            if not sched.has_unstarted(token):
                gaps.append("gap")
            await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        sched._live_pump_interval_s = 0.001
        await sched.note_thread_known(token, exited)
        await sched.enqueue(_job())
        tg.start_soon(watch)
        await anyio.sleep(0.01)
        exited.set()
    assert started and gaps == []
