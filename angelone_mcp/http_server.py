"""Single-account Streamable HTTP entry point for Render."""
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import history, instruments, market
from .client import AngelError, history_error
from .server import _records, estimate_costs, get_live_oi, list_expiries, mcp, search_instruments


public = MCPServer(name="angelone-public")
read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
for tool in (estimate_costs, list_expiries, get_live_oi, history.start_history, history.read_history, history.backtest_strategy):
    public.tool(annotations=read_only)(tool)

_history_lock = threading.Lock()
_next_history = 0.0


@public.tool(name="get_candles", annotations=read_only)
def public_candles(symbol: str, exchange: str = "NSE", interval: str = "1d",
                   from_date: str | None = None, to_date: str | None = None,
                   days: int | None = None, limit: int = 200) -> dict:
    """Historical OHLCV for NIFTY, SBIN or MCX mini futures.
    GOLDM, SILVERM, CRUDEOILM and NATGASMINI select the nearest unexpired future.
    For a specific contract pass its full symbol and exchange MCX. Intervals: 1m/3m/5m/10m/15m/30m/1h/1d.
    Use IST YYYY-MM-DD or YYYY-MM-DD HH:MM. Choose from_date or days.
    Up to 365 days daily or 30 days intraday, returning the latest 1-500 bars.
    For maximum history or backtests use start_history instead."""
    global _next_history
    iv = market.norm_interval(interval)
    maximum = 365 if iv == "ONE_DAY" else 30
    if not 1 <= limit <= 500 or not 1 <= len(symbol.strip()) <= 80 or len(exchange) > 8:
        raise ValueError("Provide a symbol, exchange and limit between 1 and 500")
    if days is not None and (from_date is not None or not 1 <= days <= maximum):
        raise ValueError(f"Choose from_date or days between 1 and {maximum}")

    exchange = instruments.data_exchange(symbol, exchange)
    opening, session_end = market.session_bounds(exchange)

    def parse(value: str, closing: bool) -> datetime:
        if len(value) == 10:
            value += " " + (session_end if closing else opening)
        return datetime.strptime(value, "%Y-%m-%d %H:%M")

    now = datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None, second=0, microsecond=0)
    end = parse(to_date, True) if to_date else now
    start = parse(from_date, False) if from_date else end - timedelta(days=days or maximum)
    if start >= end or end - start > timedelta(days=maximum) or end.date() > now.date():
        raise ValueError(f"Choose an ordered range of at most {maximum} days ending by today")
    if not all(os.getenv(k, "").strip() for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")):
        raise ValueError("Historical data requires Angel One credentials on the server")
    if not _history_lock.acquire(blocking=False):
        raise ValueError("Historical data is busy. Retry shortly.")
    try:
        if time.monotonic() < _next_history:
            raise ValueError("Wait 3 seconds between public history requests")
        _next_history = time.monotonic() + 3
        try:
            df = market.candles(symbol, exchange, iv, str(start), str(end), cache=False)
        except Exception as exc:
            # Broker errors can contain account identifiers and request details.
            if isinstance(exc, AngelError) and str(exc).startswith("No candles"):
                raise ValueError("No candles for this instrument and date range") from None
            _next_history = time.monotonic() + 15
            raise ValueError(history_error(exc)) from None
        return {"symbol": df.attrs["symbol"], "interval": iv, "rows_total": len(df),
                "first": str(df.index[0]), "last": str(df.index[-1]), "candles": _records(df, limit)}
    finally:
        _history_lock.release()


@public.tool(name="search_instruments", annotations=read_only)
def search_public(query: str, exchange: str | None = None, instrument_type: str | None = None,
                  limit: int = 25) -> list[dict]:
    """Search the public Angel One instrument directory by symbol or name. MCX mini names default to FUTCOM."""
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
