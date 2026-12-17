"""Historical candles (chunked to Angel's per-request limits) and live quotes."""
from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from . import instruments
from .client import AngelError, session

INTERVALS = {
    # name: (max days per request, pandas freq, minutes)
    "ONE_MINUTE": (30, "1min", 1),
    "THREE_MINUTE": (60, "3min", 3),
    "FIVE_MINUTE": (100, "5min", 5),
    "TEN_MINUTE": (100, "10min", 10),
    "FIFTEEN_MINUTE": (200, "15min", 15),
    "THIRTY_MINUTE": (200, "30min", 30),
    "ONE_HOUR": (400, "60min", 60),
    "ONE_DAY": (2000, "1D", 375),
}
ALIASES = {"1m": "ONE_MINUTE", "3m": "THREE_MINUTE", "5m": "FIVE_MINUTE", "10m": "TEN_MINUTE",
           "15m": "FIFTEEN_MINUTE", "30m": "THIRTY_MINUTE", "1h": "ONE_HOUR", "60m": "ONE_HOUR",
           "1d": "ONE_DAY", "d": "ONE_DAY", "day": "ONE_DAY"}

_cache: dict[tuple, pd.DataFrame] = {}


def norm_interval(interval: str) -> str:
    i = interval.strip()
    i = ALIASES.get(i.lower(), i.upper())
    if i not in INTERVALS:
        raise AngelError(f"Bad interval {interval}. Use one of {list(INTERVALS)} or {list(ALIASES)}")
    return i


def session_bounds(exchange: str) -> tuple[str, str]:
    # Include the later MCX winter close. The broker supplies only traded bars.
    return ("09:00", "23:55") if exchange == "MCX" else ("09:15", "15:30")


def _parse_dt(s: str | None, default: datetime) -> datetime:
    if not s:
        return default
    return pd.to_datetime(s).to_pydatetime().replace(tzinfo=None)


def candles(symbol: str, exchange: str = "NSE", interval: str = "ONE_DAY",
            from_date: str | None = None, to_date: str | None = None, days: int | None = None,
            *, cache: bool = True) -> pd.DataFrame:
    """OHLCV DataFrame indexed by IST timestamp (tz-naive). Splits long ranges into allowed chunks."""
    iv = norm_interval(interval)
    inst = instruments.resolve_data(symbol, exchange)
    opening, closing = session_bounds(inst["exch_seg"])
    end = _parse_dt(to_date, datetime.now(instruments.IST).replace(tzinfo=None))
    if from_date:
        start = _parse_dt(from_date, end)
    else:
        start = end - timedelta(days=days or (365 if iv == "ONE_DAY" else 30))
    if start.hour == 0 and start.minute == 0 and iv != "ONE_DAY":
        start = datetime.combine(start.date(), datetime.strptime(opening, "%H:%M").time())
    if end.hour == 0 and end.minute == 0:
        end = datetime.combine(end.date(), datetime.strptime(closing, "%H:%M").time())

    key = (inst["exch_seg"], inst["token"], iv, start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"))
    if cache and key in _cache:
        return _cache[key].copy()

    max_days = INTERVALS[iv][0]
    rows: list[list] = []
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=max_days), end)
        params = {"exchange": inst["exch_seg"], "symboltoken": str(inst["token"]), "interval": iv,
                  "fromdate": cur.strftime("%Y-%m-%d %H:%M"), "todate": nxt.strftime("%Y-%m-%d %H:%M")}
        try:
            data = session.data("getCandleData", params)
        except AngelError as e:
            if "No Data" in str(e) or "AB9019" in str(e):
                data = []
            else:
                raise
        rows.extend(data or [])
        cur = nxt + timedelta(minutes=1)

    if not rows:
        raise AngelError(f"No candles for {inst['symbol']} {iv} {start:%Y-%m-%d} -> {end:%Y-%m-%d}")
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"]).dt.tz_localize(None)
    df = df.drop_duplicates("ts").set_index("ts").sort_index().astype(float)
    df.attrs.update(symbol=inst["symbol"], token=inst["token"], exchange=inst["exch_seg"], interval=iv)
    # Don't cache ranges that end "now" for long — but repeated backtests within a session benefit.
    if cache:
        _cache[key] = df
    return df.copy()


def quotes(symbols: list[str], exchange: str = "NSE", mode: str = "FULL") -> list[dict]:
    """Live quotes for up to 50 symbols per call. Symbols may be 'EXCH:SYMBOL' to mix exchanges."""
    by_ex: dict[str, list[str]] = {}
    meta: dict[str, dict] = {}
    for s in symbols:
        ex, sym = (s.split(":", 1) if ":" in s else (exchange, s))
        inst = instruments.resolve_data(sym, ex)
        by_ex.setdefault(inst["exch_seg"], []).append(str(inst["token"]))
        meta[f"{inst['exch_seg']}:{inst['token']}"] = inst
    out: list[dict] = []
    flat = [(ex, t) for ex, toks in by_ex.items() for t in toks]
    for i in range(0, len(flat), 50):
        batch: dict[str, list[str]] = {}
        for ex, t in flat[i:i + 50]:
            batch.setdefault(ex, []).append(t)
        data = session.data("getMarketData", mode.upper(), batch) or {}
        for q in data.get("fetched", []):
            q.pop("depth", None) if mode.upper() != "FULL" else None
            out.append(q)
    return out


def ltp_map(tokens_by_ex: dict[str, list[str]]) -> dict[str, dict]:
    """token -> FULL quote for many tokens (chunked by 50)."""
    res: dict[str, dict] = {}
    flat = [(ex, t) for ex, toks in tokens_by_ex.items() for t in toks]
    for i in range(0, len(flat), 50):
        batch: dict[str, list[str]] = {}
        for ex, t in flat[i:i + 50]:
            batch.setdefault(ex, []).append(t)
        data = session.data("getMarketData", "FULL", batch) or {}
        for q in data.get("fetched", []):
            res[str(q.get("symbolToken"))] = q
    return res
