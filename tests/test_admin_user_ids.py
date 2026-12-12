"""#1589 / #1133: `admin_user_ids` (host operators) and `approver_user_ids`.

Host-wide actions (`/restart`, `/auth codex`, `/config` trigger pause/resume)
go through the same dispatch admin gate as the settings commands (#1042);
with `admin_user_ids` set only a listed user passes, in any chat. Empty means
the behaviour from before: `/restart` open, the rest admin-or-private.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from tests.telegram_fakes import FakeBot, FakeTransport, make_cfg
from untether.settings import TelegramTransportSettings
from untether.telegram.api_schemas import ChatMember
from untether.telegram.commands import auth as auth_mod
from untether.telegram.commands import config as config_mod
from untether.telegram.commands import dispatch as dispatch_mod
from untether.telegram.commands import restart as restart_mod
from untether.telegram.commands.dispatch import _dispatch_command
from untether.telegram.commands.overrides import HOST_ADMIN_DENIED
from untether.telegram.types import TelegramIncomingMessage

GROUP = -1001234
ADMIN = 11
MEMBER = 22
SETTINGS_DENIED = "changing settings is restricted to group admins."


def _settings(**extra) -> TelegramTransportSettings:
    return TelegramTransportSettings.model_validate(
        {"bot_token": "123:fake", "chat_id": 1, "allowed_user_ids": [ADMIN, MEMBER]}
        | extra
    )


def test_defaults_are_empty_and_lists_parse() -> None:
    s = _settings()
    assert s.admin_user_ids == [] and s.approver_user_ids == []
    s = _settings(admin_user_ids=[ADMIN], approver_user_ids=[ADMIN, MEMBER])
    assert s.admin_user_ids == [ADMIN] and s.approver_user_ids == [ADMIN, MEMBER]


@pytest.mark.parametrize("key", ["admin_user_ids", "approver_user_ids"])
def test_ids_must_be_ints(key: str) -> None:
    with pytest.raises(ValidationError):
        _settings(**{key: ["11"]})


def test_both_hot_reload() -> None:
    cfg = make_cfg(FakeTransport())
    cfg.update_from(_settings(admin_user_ids=[ADMIN], approver_user_ids=[MEMBER]))
    assert cfg.admin_user_ids == (ADMIN,) and cfg.approver_user_ids == (MEMBER,)
    cfg.update_from(_settings())
    assert cfg.admin_user_ids == () and cfg.approver_user_ids == ()


class _Recorder:
    """Wraps a real backend: keeps its ``admin_gate``, records ``handle``."""

    def __init__(self, real) -> None:
        self.admin_gate = real.admin_gate
        self.handled = 0

    async def handle(self, ctx):
        self.handled += 1


def _cfg(*, admins: tuple[int, ...], status: str = "member"):
    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg.admin_user_ids = admins
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    bot.get_chat_member = AsyncMock(return_value=ChatMember(status=status))  # type: ignore[method-assign]
    return cfg, transport, bot


async def _type(cfg, monkeypatch, backend, command, args, *, sender, private):
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    chat_id = sender if private else GROUP
    text = f"/{command} {args}".rstrip()
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=chat_id,
        message_id=7,
        text=text,
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=sender,
        chat_type="private" if private else "supergroup",
    )
    await _dispatch_command(
        cfg, msg, text, command, args, {}, AsyncMock(), None, False, None, None
    )


HOST_ACTIONS = [
    ("restart", restart_mod.BACKEND, ""),
    ("auth", auth_mod.BACKEND, "codex"),
    ("auth", auth_mod.BACKEND, "codex confirm"),  # #1655: same gates
    ("config", config_mod.BACKEND, "tg:pause"),
    ("config", config_mod.BACKEND, "tg:resume"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("command", "real", "args"), HOST_ACTIONS)
@pytest.mark.parametrize("private", [True, False], ids=["private", "group"])
async def test_non_operator_refused_everywhere(
    monkeypatch, command, real, args, private
) -> None:
    """A group admin in a group, or anyone in their own private chat, is
    still refused when they aren't in admin_user_ids; no member lookup."""
    cfg, transport, bot = _cfg(admins=(ADMIN,), status="administrator")
    backend = _Recorder(real)
    await _type(
        cfg, monkeypatch, backend, command, args, sender=MEMBER, private=private
    )
    assert backend.handled == 0
    assert [c["message"].text for c in transport.send_calls] == [HOST_ADMIN_DENIED]
    bot.get_chat_member.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(("command", "real", "args"), HOST_ACTIONS)
async def test_operator_passes_in_a_group_without_lookup(
    monkeypatch, command, real, args
) -> None:
    cfg, transport, bot = _cfg(admins=(ADMIN,), status="member")
    backend = _Recorder(real)
    await _type(cfg, monkeypatch, backend, command, args, sender=ADMIN, private=False)
    assert backend.handled == 1
    bot.get_chat_member.assert_not_awaited()


@pytest.mark.anyio
async def test_empty_list_restart_stays_open(monkeypatch) -> None:
    """Empty admin_user_ids: `/restart` from a plain group member still runs."""
    cfg, _transport, bot = _cfg(admins=(), status="member")
    backend = _Recorder(restart_mod.BACKEND)
    await _type(cfg, monkeypatch, backend, "restart", "", sender=MEMBER, private=False)
    assert backend.handled == 1
    bot.get_chat_member.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("command", "real", "args"), [h for h in HOST_ACTIONS if h[0] != "restart"]
)
async def test_empty_list_keeps_admin_or_private(
    monkeypatch, command, real, args
) -> None:
    """Empty admin_user_ids: `/auth codex` and trigger pause/resume keep the
    group-admin check, and a private chat passes, as before."""
    cfg, transport, _bot = _cfg(admins=(), status="member")
    backend = _Recorder(real)
    await _type(cfg, monkeypatch, backend, command, args, sender=MEMBER, private=False)
    assert backend.handled == 0
    assert transport.send_calls[-1]["message"].text != HOST_ADMIN_DENIED

    await _type(cfg, monkeypatch, backend, command, args, sender=MEMBER, private=True)
    assert backend.handled == 1


def test_only_trigger_pause_resume_is_host_wide_in_config() -> None:
    gate = config_mod.ConfigCommand.admin_gate
    assert gate("tg:pause").host_wide and gate("tg:resume").host_wide
    assert not gate("vb:on").host_wide
    assert gate("tg") is None  # opening the page stays open


@pytest.mark.anyio
async def test_ids_outside_allowlist_warn_and_notify() -> None:
    """Review follow-up: a listed id that isn't in allowed_user_ids is refused
    before any role check, so a typo would lock everyone out silently."""
    from structlog.testing import capture_logs

    from untether.telegram.loop import _warn_role_ids_outside_allowlist

    cfg, transport, _bot = _cfg(admins=(ADMIN, 999))
    cfg.allowed_user_ids = (ADMIN, MEMBER)
    cfg.approver_user_ids = (MEMBER, 888)

    with capture_logs() as logs:
        await _warn_role_ids_outside_allowlist(cfg)

    warn = [r for r in logs if r.get("event") == "config.role_ids_not_allowed"]
    assert len(warn) == 1 and warn[0]["log_level"] == "warning"
    assert warn[0]["admin_user_ids"] == [999]
    assert warn[0]["approver_user_ids"] == [888]
    texts = [c["message"].text for c in transport.send_calls]
    # one notice per admin DM (each allowed user's private chat)
    assert len(texts) == 2 and all("999" in t and "888" in t for t in texts)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("allowed", "admins"), [((ADMIN, MEMBER), (ADMIN,)), ((), (999,))]
)
async def test_ids_inside_allowlist_or_open_bot_are_quiet(allowed, admins) -> None:
    from untether.telegram.loop import _warn_role_ids_outside_allowlist

    cfg, transport, _bot = _cfg(admins=admins)
    cfg.allowed_user_ids = allowed  # () = allow_any_user: everyone passes
    await _warn_role_ids_outside_allowlist(cfg)
    assert transport.send_calls == []
