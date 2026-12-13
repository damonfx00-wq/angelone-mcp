"""Single-account Streamable HTTP entry point for Render."""
import os
import secrets

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .server import mcp


def create_app() -> ASGIApp:
    token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise RuntimeError("Set MCP_AUTH_TOKEN to a random token of at least 32 ASCII characters without spaces.")

    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    security = TransportSecuritySettings(
        allowed_hosts=[hostname, f"{hostname}:443"],
        allowed_origins=[f"https://{hostname}"],
    ) if hostname else None
    transport = mcp.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security,
    )

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        # Forward lifespan events so the SDK starts and stops its session manager.
        if scope["type"] == "http":
            if scope["path"] == "/healthz" and scope["method"] in {"GET", "HEAD"}:
                await JSONResponse({"status": "ok"})(scope, receive, send)
                return
            scheme, _, supplied = Headers(scope=scope).get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not secrets.compare_digest(supplied.encode(), token.encode()):
                response = JSONResponse({"error": "Unauthorized"}, 401, {"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await transport(scope, receive, send)

    return app


if __name__ == "__main__":
    host = "0.0.0.0" if os.getenv("RENDER_EXTERNAL_HOSTNAME") else "127.0.0.1"
    uvicorn.run(create_app(), host=host, port=int(os.getenv("PORT", "10000")))
