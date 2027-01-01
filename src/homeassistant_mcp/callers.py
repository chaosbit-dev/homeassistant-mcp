"""Per-request access to the caller's identity and that caller's Home Assistant clients."""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio

from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.ha_ws import HomeAssistantWebSocketClient, HomeAssistantWSError
from homeassistant_mcp.household import CallRefusedError, HouseholdClient
from homeassistant_mcp.identity import IDENTITY_SCOPE_KEY, Identity, IdentityError

if TYPE_CHECKING:
    from homeassistant_mcp.config import Settings

AUDIT_LOGGER = "homeassistant_mcp.audit"
ADMIN_CHECK_SECONDS = 3600.0
ADMIN_CHECK_TIMEOUT = 15.0

# The name every audit line written during this call carries.
current_caller: ContextVar[str | None] = ContextVar("current_caller", default=None)


class CallerFilter(logging.Filter):
    """Prefix each audit line with who called, so no audit call site can forget it."""

    def filter(self, record: logging.LogRecord) -> bool:
        caller = current_caller.get()
        if caller is not None:
            record.msg = f"caller={caller} {record.msg}"
        return True


@dataclass
class CallerClients:
    """One person's clients. Nothing here ever holds another person's token."""

    identity: Identity
    ha: HomeAssistantClient
    ha_ws: HomeAssistantWebSocketClient
    _checked_at: float | None = field(default=None, repr=False)

    @classmethod
    def build(cls, settings: Settings, identity: Identity) -> CallerClients:
        ws = HomeAssistantWebSocketClient(settings, token=identity.ws_token)
        ha = (
            HomeAssistantClient(settings, token=identity.token)
            if identity.role == "owner"
            else HouseholdClient(settings, identity, ws)
        )
        return cls(identity=identity, ha=ha, ha_ws=ws)

    async def check_not_admin(self) -> None:
        """Refuse a household identity whose token turns out to be an admin's.

        This catches a token created while signed in as the wrong person. A pass is
        remembered for an hour; a failure is checked again on the next call.
        """
        if self.identity.role == "owner":
            return
        now = time.monotonic()
        if self._checked_at is not None and now - self._checked_at < ADMIN_CHECK_SECONDS:
            return
        self._checked_at = None
        try:
            with anyio.fail_after(ADMIN_CHECK_TIMEOUT):
                user = await self.ha_ws.current_user()
        except (HomeAssistantWSError, TimeoutError) as exc:
            raise CallRefusedError("Could not check your account. Try again.") from exc
        if user.get("is_admin") is not False or user.get("is_owner") is not False:
            raise CallRefusedError(
                "This connector's token for you belongs to an admin account, so it is refused."
            )
        self._checked_at = now


def identity_of(request_context: Any) -> Identity | None:
    """The caller's identity; None only when the server runs for a single local user."""
    if "clients" not in request_context.lifespan_context:
        return None
    scope = getattr(request_context.request, "scope", None)
    identity = scope.get(IDENTITY_SCOPE_KEY) if isinstance(scope, dict) else None
    if not isinstance(identity, Identity):
        # Unreachable behind the Access middleware; refuse rather than act as anyone.
        raise IdentityError("no verified caller on this request")
    return identity


def clients_of(request_context: Any) -> CallerClients | None:
    identity = identity_of(request_context)
    if identity is None:
        return None
    clients: CallerClients = request_context.lifespan_context["clients"][identity.name]
    return clients


def get_ha(ctx: Any) -> HomeAssistantClient:
    """The caller's REST client."""
    clients = clients_of(ctx.request_context)
    ha: HomeAssistantClient = (
        clients.ha if clients else ctx.request_context.lifespan_context["ha"]
    )
    return ha


def get_ws(ctx: Any) -> HomeAssistantWebSocketClient:
    """The caller's WebSocket client."""
    clients = clients_of(ctx.request_context)
    ws: HomeAssistantWebSocketClient = (
        clients.ha_ws if clients else ctx.request_context.lifespan_context["ha_ws"]
    )
    return ws
