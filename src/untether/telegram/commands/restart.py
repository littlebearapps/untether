"""Command backend for graceful restart."""

from __future__ import annotations

from ...commands import CommandBackend, CommandContext, CommandResult
from ...shutdown import is_shutting_down, request_shutdown
from .overrides import AdminGate

# #1589: drains every chat's runs. Only `admin_user_ids` restricts it; with
# none set it stays open to any allowed user, as before.
_RESTART_GATE = AdminGate(
    missing_sender="cannot verify sender for /restart.",
    failed_member="failed to verify permissions for /restart.",
    denied="/restart is restricted to Untether's admins.",
    host_wide=True,
    group_admin=False,
)


class RestartCommand:
    """Gracefully drain active runs and restart Untether."""

    id = "restart"
    description = "Gracefully restart Untether"

    @staticmethod
    def admin_gate(args_text: str) -> AdminGate:
        return _RESTART_GATE

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        if is_shutting_down():
            return CommandResult(
                text="Already restarting — waiting for active runs to finish.",
                notify=True,
            )

        # #559: record the originating chat so the drain loop can confirm the
        # precise self-restart case when this chat is the sole active run.
        request_shutdown(origin_chat_id=ctx.message.channel_id)
        return CommandResult(
            text="Draining active runs… will restart shortly.",
            notify=True,
        )


BACKEND: CommandBackend = RestartCommand()
