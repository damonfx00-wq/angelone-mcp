"""Single-account Streamable HTTP entry point for Render."""
import os
import secrets
from contextlib import asynccontextmanager

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .server import estimate_costs, list_expiries, mcp, search_instruments


public = MCPServer(name="angelone-public")
public.tool()(estimate_costs)
public.tool()(list_expiries)


@public.tool(name="search_instruments")
def search_public(query: str, exchange: str | None = None, instrument_type: str | None = None,
                  limit: int = 25) -> list[dict]:
    """Search the public Angel One instrument directory by symbol or name."""
    if not 2 <= len(query.strip()) <= 80 or not 1 <= limit <= 50:
        raise ValueError("Use a 2-80 character query and a limit between 1 and 50")
    return search_instruments(query, exchange, instrument_type, limit)


def create_app() -> ASGIApp:
    token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        token = ""  # Invalid configuration disables all private tools.

    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    security = TransportSecuritySettings(
        allowed_hosts=[hostname, f"{hostname}:443"],
        allowed_origins=[f"https://{hostname}"],
    ) if hostname else None
    anonymous = public.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security,
    )
    private = mcp.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security,
    ) if token else None

    if private is not None:
        public_lifespan = anonymous.router.lifespan_context

        @asynccontextmanager
        async def lifespan(server):
            async with public_lifespan(server), private.router.lifespan_context(private):
                yield

        anonymous.router.lifespan_context = lifespan

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        # Forward lifespan events so the SDK starts and stops its session manager.
        if scope["type"] == "http":
            if scope["path"] == "/healthz" and scope["method"] in {"GET", "HEAD"}:
                await JSONResponse({"status": "ok"})(scope, receive, send)
                return
            auth = Headers(scope=scope).get("authorization")
            if auth is None:
                await anonymous(scope, receive, send)
                return
            scheme, _, supplied = auth.partition(" ")
            if private is None or scheme.lower() != "bearer" or not secrets.compare_digest(supplied.encode(), token.encode()):
                response = JSONResponse({"error": "Unauthorized"}, 401, {"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
            await private(scope, receive, send)
            return
        await anonymous(scope, receive, send)

    return app


if __name__ == "__main__":
    host = "0.0.0.0" if os.getenv("RENDER_EXTERNAL_HOSTNAME") else "127.0.0.1"
    uvicorn.run(create_app(), host=host, port=int(os.getenv("PORT", "10000")))
