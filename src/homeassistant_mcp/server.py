"""MCPServer definition and entry point."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ListToolsResult, TextContent

from homeassistant_mcp.callers import (
    AUDIT_LOGGER,
    CallerClients,
    CallerFilter,
    clients_of,
    current_caller,
    identity_of,
)
from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.config import Settings
from homeassistant_mcp.ha_ws import HomeAssistantWebSocketClient
from homeassistant_mcp.household import HOUSEHOLD_TOOLS, CallRefusedError
from homeassistant_mcp.identity import load_identities

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
    from mcp.server.mcpserver import Context
    from starlette.types import ASGIApp

    from homeassistant_mcp.identity import Identity

_audit = logging.getLogger(AUDIT_LOGGER)
_audit.addFilter(CallerFilter())


HTTP_HOST = "0.0.0.0"


@asynccontextmanager
async def app_lifespan(server: MCPServer) -> AsyncIterator[dict[str, Any]]:
    """Manage HA client lifecycle."""
    _ = server  # required by MCPServer lifespan signature
    settings = Settings()
    if settings.transport == "http" and settings.require_access_jwt:
        # No "ha"/"ha_ws" keys here on purpose: a tool that skips get_ha()/get_ws()
        # fails instead of acting with someone else's token.
        identities = load_identities(settings, os.environ)
        clients = {i.name: CallerClients.build(settings, i) for i in identities.values()}
        for entry in clients.values():
            await entry.ha.start()
        try:
            yield {"clients": clients, "settings": settings}
        finally:
            for entry in clients.values():
                await entry.ha.stop()
        return

    client = HomeAssistantClient(settings)
    await client.start()
    # Ephemeral-per-op WebSocket client for registry/config mutation (person + registry).
    # It opens a fresh connection per command, so there is nothing to start/stop.
    ws_client = HomeAssistantWebSocketClient(settings)
    try:
        yield {"ha": client, "ha_ws": ws_client, "settings": settings}
    finally:
        await client.stop()


def _offered(identity: Identity | None, tool: str) -> bool:
    return identity is None or identity.role == "owner" or tool in HOUSEHOLD_TOOLS


def _refusal(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


class HomeAssistantMCPServer(MCPServer[Any]):
    """Refuses tools outside the caller's role, and audits every change and refusal."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> Any:
        if context is None:
            raise RuntimeError("no request context")
        clients = clients_of(context.request_context)
        if clients is None:
            return await super().call_tool(name, arguments, context)
        reset = current_caller.set(clients.identity.name)
        try:
            return await self._call_as(clients, name, arguments, context)
        finally:
            current_caller.reset(reset)

    async def _call_as(
        self,
        clients: CallerClients,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any],
    ) -> Any:
        tool = self._tool_manager.get_tool(name)
        if not _offered(clients.identity, name):
            # An unregistered name is the caller's text, so it is not logged.
            _audit.warning("tool=%s REFUSED — not offered", name if tool else "(unknown)")
            return _refusal("Unknown tool.")
        changes = tool is not None and not (tool.annotations and tool.annotations.read_only_hint)
        try:
            await clients.check_not_admin()
            result = await super().call_tool(name, arguments, context)
        except Exception as exc:
            refused = exc if isinstance(exc, CallRefusedError) else exc.__cause__
            if isinstance(refused, CallRefusedError):
                _audit.warning("tool=%s REFUSED — %s", name, refused)
                return _refusal(str(refused))
            if changes:
                _audit.warning("tool=%s failed", name)
            raise
        except anyio.get_cancelled_exc_class():
            if changes:
                # Home Assistant may already have acted.
                _audit.warning("tool=%s cancelled, outcome unknown", name)
            raise
        if changes:
            # Not "done": a tool can return an error as text.
            _audit.info("tool=%s returned", name)
        return result


async def _filter_tools(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    """`tools/list` shows only the tools the caller's role offers."""
    result = await call_next(ctx)
    if ctx.method != "tools/list":
        return result
    identity = identity_of(ctx)
    if isinstance(result, ListToolsResult):
        tools = [t for t in result.tools if _offered(identity, t.name)]
        return result.model_copy(update={"tools": tools})
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        return {**result, "tools": [t for t in result["tools"] if _offered(identity, t["name"])]}
    return result


mcp = HomeAssistantMCPServer(
    "homeassistant",
    lifespan=app_lifespan,
    middleware=[_filter_tools],
)

# Register tools — importing the modules triggers @mcp.tool() decorators
import homeassistant_mcp.tools.areas  # noqa: E402
import homeassistant_mcp.tools.automations  # noqa: E402
import homeassistant_mcp.tools.cameras  # noqa: E402
import homeassistant_mcp.tools.entities  # noqa: E402
import homeassistant_mcp.tools.history  # noqa: E402
import homeassistant_mcp.tools.logbook  # noqa: E402
import homeassistant_mcp.tools.media  # noqa: E402
import homeassistant_mcp.tools.person  # noqa: E402
import homeassistant_mcp.tools.registry  # noqa: E402
import homeassistant_mcp.tools.scenes  # noqa: E402
import homeassistant_mcp.tools.services  # noqa: E402, F401


def build_http_app(settings: Settings) -> ASGIApp:
    """The streamable-HTTP app, gated by Cloudflare Access when enabled.

    Builds the Starlette app from the module-level `mcp` instance (the one the tool
    modules import and register against), optionally wraps it with the Access JWT
    middleware, and serves it via uvicorn — mirroring MCPServer.run_streamable_http_async
    so session/lifespan behavior is unchanged.

    (TRAP) Under mcp 1.x these were assigned onto `mcp.settings` before building the
    app. In 2.x MCPServer.settings has no host/port/transport_security fields at all
    (only debug, log_level, warn_on_duplicate_*, dependencies, lifespan, auth), so
    those assignments raise. They are streamable_http_app() arguments now.
    """
    from homeassistant_mcp.access import CloudflareAccessMiddleware, CloudflareAccessValidator

    # "0.0.0.0": the origin is reached via in-cluster ClusterIP.
    # DNS-rebinding protection stays OFF deliberately, as it was under 1.x — this
    # listener is not directly exposed. Passing it explicitly rather than relying on
    # the 2.x default keeps that a stated decision rather than an accident.
    app: ASGIApp = mcp.streamable_http_app(
        host=HTTP_HOST,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    if settings.require_access_jwt:
        validator = CloudflareAccessValidator(settings)
        app = CloudflareAccessMiddleware(app, validator, load_identities(settings, os.environ))
    return app


def _run_http(settings: Settings) -> None:
    import uvicorn

    config = uvicorn.Config(
        build_http_app(settings),
        host=HTTP_HOST,
        port=settings.http_port,
        # log_level is one of the few fields that survives on MCPServer.settings.
        log_level=mcp.settings.log_level.lower(),
    )
    uvicorn.Server(config).run()


def main() -> None:
    settings = Settings()
    if settings.transport == "http":
        _run_http(settings)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
