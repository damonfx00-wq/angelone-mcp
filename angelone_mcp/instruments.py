"""Angel One scrip master (instrument list) download, cache and lookup."""
from __future__ import annotations

import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from .client import DATA_DIR, AngelError

SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
CACHE_FILE = DATA_DIR / "scrip_master.json"

# Spot index tokens (NSE / BSE) used for option chains and index candles.
INDEX_TOKENS = {
    "NIFTY": ("NSE", "99926000", "Nifty 50"),
    "BANKNIFTY": ("NSE", "99926009", "Nifty Bank"),
    "FINNIFTY": ("NSE", "99926037", "Nifty Fin Service"),
    "MIDCPNIFTY": ("NSE", "99926074", "NIFTY MID SELECT"),
    "NIFTYNXT50": ("NSE", "99926013", "Nifty Next 50"),
    "INDIAVIX": ("NSE", "99926017", "India VIX"),
    "SENSEX": ("BSE", "99919000", "SENSEX"),
    "BANKEX": ("BSE", "99919012", "BANKEX"),
}

IST = ZoneInfo("Asia/Kolkata")
_MINIS = {
    "GOLDM": "GOLDM", "GOLDMINI": "GOLDM",
    "SILVERM": "SILVERM", "SILVERMINI": "SILVERM",
    "CRUDEOILM": "CRUDEOILM", "CRUDEMINI": "CRUDEOILM", "CRUDEOILMINI": "CRUDEOILM",
    "NATGASMINI": "NATGASMINI", "NATURALGASMINI": "NATGASMINI",
}


def mini_root(symbol: str) -> str | None:
    key = symbol.strip().upper().removeprefix("MCX:")
    return _MINIS.get(key.replace(" ", "").replace("-", "").replace("_", ""))


def data_exchange(symbol: str, exchange: str) -> str:
    ex = exchange.strip().upper()
    if ex == "NSE" and mini_root(symbol):
        return "MCX"
    return ex


def resolve_data(symbol: str, exchange: str) -> dict:
    """Only market data may use a moving futures alias. Orders use resolve directly."""
    ex = data_exchange(symbol, exchange)
    root = mini_root(symbol)
    if ex == "MCX" and root:
        rows, _ = derivative_contracts(root, None, ex, futures=True)
        return rows[COLS].iloc[0].to_dict()
    return resolve(symbol, ex)


_df: pd.DataFrame | None = None


def _download() -> list[dict]:
    r = requests.get(SCRIP_MASTER_URL, timeout=120)
    r.raise_for_status()
    data = r.json()
    CACHE_FILE.write_text(json.dumps(data), encoding="utf-8")
    return data


def load(force: bool = False) -> pd.DataFrame:
    """Load the scrip master, refreshing the on-disk cache once per day."""
    global _df
    fresh = CACHE_FILE.exists() and (
        datetime.fromtimestamp(CACHE_FILE.stat().st_mtime, IST).date() == datetime.now(IST).date()
    )
    if _df is not None and fresh and not force:
        return _df
    data = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if fresh and not force else _download()
    df = pd.DataFrame(data)
    df["strike"] = pd.to_numeric(df["strike"], errors="coerce") / 100.0  # stored in paise
    df.loc[df["strike"] <= 0, "strike"] = None
    df["lotsize"] = pd.to_numeric(df["lotsize"], errors="coerce").fillna(1).astype(int)
    df["tick_size"] = pd.to_numeric(df["tick_size"], errors="coerce") / 100.0
    df["expiry_dt"] = pd.to_datetime(df["expiry"], format="%d%b%Y", errors="coerce")
    df["symbol_u"] = df["symbol"].str.upper()
    df["name_u"] = df["name"].str.upper()
    _df = df
    return df


COLS = ["exch_seg", "symbol", "token", "name", "instrumenttype", "expiry", "strike", "lotsize", "tick_size"]


def search(query: str, exchange: str | None = None, instrumenttype: str | None = None, limit: int = 25) -> list[dict]:
    df = load()
    q = query.strip().upper()
    root = mini_root(q)
    if root and (exchange or "MCX").upper() == "MCX":
        q = root
        exchange = "MCX"
        instrumenttype = instrumenttype or "FUTCOM"
        m = df["name_u"] == q
        if instrumenttype.upper() == "FUTCOM":
            m &= df["expiry_dt"] >= pd.Timestamp(datetime.now(IST).date())
    else:
        m = df["symbol_u"].str.contains(q, regex=False) | (df["name_u"] == q)
    if exchange:
        m &= df["exch_seg"] == exchange.upper()
    if instrumenttype:
        m &= df["instrumenttype"] == instrumenttype.upper()
    res = df[m].copy()
    # Exact matches first, then cash-segment, then nearest expiry.
    res["_rank"] = (res["symbol_u"] != q) * 4 + (res["symbol_u"] != q + "-EQ") * 2 + (res["name_u"] != q) * 1
    res = res.sort_values(["_rank", "expiry_dt", "strike"], na_position="first")
    return res[COLS].head(limit).astype(object).where(res[COLS].head(limit).notna(), None).to_dict("records")


def resolve(symbol: str, exchange: str = "NSE") -> dict:
    """Resolve a user-friendly symbol (e.g. 'SBIN', 'NIFTY', 'NIFTY26NOV2624000CE') to token info."""
    s = symbol.strip().upper()
    ex = exchange.strip().upper()
    if ex == "NSE" and s in {"NIFTY 50", "NIFTY50", "99926000"}:
        s = "NIFTY"
    if s in INDEX_TOKENS and ex in {"NSE", "BSE"}:
        iex, tok, name = INDEX_TOKENS[s]
        return {"exch_seg": iex, "symbol": name, "token": tok, "name": s, "instrumenttype": "AMXIDX",
                "lotsize": 1, "tick_size": 0.05, "expiry": "", "strike": None}
    if s.isdigit():
        hit = load().query("token == @s and exch_seg == @ex")
    else:
        df = load()
        hit = df[(df["exch_seg"] == ex) & (df["symbol_u"].isin([s, f"{s}-EQ", f"{s}-BE"]))]
    if hit.empty:
        sugg = [r["symbol"] for r in search(s.split("-")[0], ex, limit=8)]
        raise AngelError(f"Symbol {s} not found on {ex}. Close matches: {sugg}")
    # Prefer -EQ series if both present.
    hit = hit.sort_values("symbol_u", key=lambda c: ~c.str.endswith("-EQ"))
    return hit[COLS].iloc[0].to_dict()


def option_contracts(underlying: str, expiry: str | None = None, exchange: str | None = None) -> tuple[pd.DataFrame, str]:
    """Return option rows (CE/PE) for an underlying and the chosen expiry (DDMONYYYY)."""
    rows, exp = derivative_contracts(underlying, expiry, exchange)
    rows["opt_type"] = rows["symbol_u"].str[-2:]
    return rows, exp


def derivative_contracts(underlying: str, expiry: str | None, exchange: str | None = None,
                         *, futures: bool = False) -> tuple[pd.DataFrame, str]:
    df = load()
    root = mini_root(underlying)
    u = root or underlying.strip().upper()
    if root and not exchange:
        exchange = "MCX"
    seg = exchange.upper() if exchange else ("BFO" if u in {"SENSEX", "BANKEX"} else "NFO")
    types = ["FUTIDX", "FUTSTK"] if futures else ["OPTIDX", "OPTSTK"]
    if seg == "MCX" and futures:
        types = ["FUTCOM"]
    opts = df[(df["exch_seg"] == seg) & (df["name_u"] == u) & df["instrumenttype"].isin(types)]
    if opts.empty:
        raise AngelError(f"No matching contracts for {u} on {seg}")
    today = pd.Timestamp(datetime.now(IST).date())
    expiries = sorted(e for e in opts["expiry_dt"].dropna().unique() if e >= today)
    if not expiries:
        raise AngelError("No upcoming expiry found")
    if expiry:
        exp = pd.to_datetime(expiry.upper(), format="%d%b%Y", errors="coerce")
        if pd.isna(exp):
            exp = pd.to_datetime(expiry, errors="coerce")
        if pd.isna(exp) or exp not in set(expiries):
            raise AngelError(f"Expiry {expiry} not available. Next: {[pd.Timestamp(e).strftime('%d%b%Y').upper() for e in expiries[:6]]}")
    else:
        exp = expiries[0]
    rows = opts[opts["expiry_dt"] == exp].copy()
    return rows, pd.Timestamp(exp).strftime("%d%b%Y").upper()


def expiries(underlying: str, kind: str = "OPT") -> list[str]:
    df = load()
    root = mini_root(underlying)
    u = root or underlying.strip().upper()
    types = ["OPTIDX", "OPTSTK"] if kind.upper().startswith("OPT") else ["FUTIDX", "FUTSTK"]
    if root:
        types = ["OPTFUT"] if kind.upper().startswith("OPT") else ["FUTCOM"]
        df = df[df["exch_seg"] == "MCX"]
    rows = df[(df["name_u"] == u) & df["instrumenttype"].isin(types)]
    today = pd.Timestamp(datetime.now(IST).date())
    return [pd.Timestamp(e).strftime("%d%b%Y").upper() for e in sorted(rows["expiry_dt"].dropna().unique()) if e >= today]


def cache_age_hours() -> float | None:
    return (time.time() - CACHE_FILE.stat().st_mtime) / 3600 if CACHE_FILE.exists() else None
