"""Temporary disk-backed history for multi-request ChatGPT research."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import backtest, instruments, market
from .client import AngelError, history_error

_root = tempfile.TemporaryDirectory(prefix="angel-history-")
_jobs: dict[str, dict] = {}
_guard = threading.Lock()
_busy = threading.Lock()
_DAY = timedelta(days=1)
_MAX_BARS = 150_000
_OHLCV = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


def _interval(value: str) -> tuple[str, str]:
    value = value.lower().strip()
    if value in {"1w", "1mo"}:
        return "ONE_DAY", value
    if re.fullmatch(r"[1-9]\d{0,2}[mh]", value) and value not in market.ALIASES:
        minutes = int(value[:-1]) * (60 if value.endswith("h") else 1)
        if minutes > 720:
            raise ValueError("Use up to 720 minutes, 1d, 1w or 1mo")
        return "ONE_MINUTE", f"{minutes}m"
    native = market.norm_interval(value)
    return native, native


def _aggregate(frame: pd.DataFrame, interval: str, exchange: str = "NSE") -> pd.DataFrame:
    # Keep each session separate, including the shorter final bar.
    if interval in {"1w", "1mo"}:
        buckets = frame.index.to_period("W-FRI" if interval == "1w" else "M")
    else:
        minutes = int(interval[:-1])
        offset = frame.index.hour * 60 + frame.index.minute - (540 if exchange == "MCX" else 555)
        buckets = [frame.index.normalize(), offset // minutes]
    return frame.assign(ts=frame.index).groupby(buckets).agg({"ts": "first", **_OHLCV}).set_index("ts")


def _date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _path(key: str) -> Path:
    # Only use server-issued IDs, never caller-supplied filesystem paths.
    if key not in _jobs:
        raise ValueError("Unknown or expired history_id. Start a new download.")
    return Path(_root.name) / (key + ".db")


def _fetch(key: str, start: date, end: date, automatic: bool) -> None:
    job = _jobs[key]
    iv = job["source_interval"]
    span = market.INTERVALS[iv][0]
    empty = 0
    try:
        if job["exchange"] == "MCX" and instruments.mini_root(job["symbol"]):
            job["contract"] = instruments.resolve_data(job["symbol"], "MCX")["symbol"]
        with closing(sqlite3.connect(_path(key))) as db:
            db.execute("CREATE TABLE bars(ts TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL) WITHOUT ROWID")
            while end >= start:
                first = max(start, end - (span - 1) * _DAY)
                try:
                    frame = market.candles(job.get("contract", job["symbol"]), job["exchange"], iv,
                                           f"{first} 00:00" if iv == "ONE_DAY" else f"{first} 00:01",
                                           f"{end} 23:59", cache=False)
                except AngelError as exc:
                    if not str(exc).startswith("No candles"):
                        raise
                    empty += 1
                    job["empty_windows"] += 1
                else:
                    empty = 0
                    if job["interval"].endswith("m"):
                        frame = _aggregate(frame, job["interval"], job["exchange"])
                    with db:
                        db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?)",
                                       ((str(t), *row) for t, *row in frame.itertuples(name=None)))
                    job["bars"] = db.total_changes
                    job["first"] = db.execute("SELECT min(ts) FROM bars").fetchone()[0]
                    job["last"] = db.execute("SELECT max(ts) FROM bars").fetchone()[0]
                job["windows_checked"] += 1
                job["checked_back_to"] = str(first)
                end = first - _DAY
                if automatic and empty >= 3:
                    job["stop_reason"] = "Three consecutive empty windows. Use explicit dates to check earlier periods."
                    break
                if end >= start:
                    time.sleep(0.6)
            if job["bars"] and job["interval"] in {"1w", "1mo"}:
                daily = pd.read_sql_query("SELECT * FROM bars ORDER BY ts", db, index_col="ts", parse_dates=["ts"])
                grouped = _aggregate(daily, job["interval"])
                with db:
                    db.execute("DELETE FROM bars")
                    db.executemany("INSERT INTO bars VALUES (?,?,?,?,?,?)",
                                   ((str(t), *row) for t, *row in grouped.itertuples(name=None)))
                job.update(bars=len(grouped), first=str(grouped.index[0]), last=str(grouped.index[-1]))
            job["status"] = "ready" if job["bars"] else "empty"
    except Exception as exc:
        # Never forward broker responses, credentials or local paths to callers.
        job["status"] = "failed"
        job["error"] = history_error(exc)
        print(f"Historical download failed ({type(exc).__name__})", flush=True)
    finally:
        _busy.release()


def start_history(symbol: str, exchange: str = "NSE", interval: str = "1d",
                  from_date: str | None = None, to_date: str | None = None) -> dict:
    """Download Angel One OHLCV to temporary storage for backtests. Use 1m/3m/5m/10m/15m/30m/1h/1d.
    Also supports 1w, 1mo and custom NSE/BSE minutes up to 720 (e.g. 2m, 45m, 2h) aligned to
    09:15 IST or 09:00 for MCX. GOLDM, SILVERM, CRUDEOILM and NATGASMINI use one nearest future. Edge bars may be partial. Dates YYYY-MM-DD IST. Omit from_date for maximum search back to 1990 or 3 consecutive
    empty windows. Poll read_history every 10 seconds with history_id until ready. Reuse this ID."""
    exchange = instruments.data_exchange(symbol, exchange)
    iv, output = _interval(interval)
    if output.endswith("m") and exchange.upper() not in {"NSE", "BSE", "NFO", "BFO", "MCX"}:
        raise ValueError("Use native intervals for this exchange")
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    start = _date(from_date) if from_date else date(1990, 1, 1)
    end = _date(to_date) if to_date else today
    if not date(1990, 1, 1) <= start <= end <= today:
        raise ValueError("Use ordered dates from 1990 through today")
    if not 1 <= len(symbol.strip()) <= 80 or exchange.upper() not in {"NSE", "BSE", "NFO", "BFO", "MCX", "CDS"}:
        raise ValueError("Provide a valid symbol and exchange")
    if not all(os.getenv(k, "").strip() for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")):
        raise ValueError("Configure the four Angel One credentials on Render first")
    with _guard:
        if not _busy.acquire(False):
            raise ValueError("A download or backtest is running. Retry later.")
        try:
            if len(_jobs) >= 3:
                oldest = next(iter(_jobs))
                _path(oldest).unlink(missing_ok=True)
                del _jobs[oldest]
            key = secrets.token_hex(16)
            job = dict(history_id=key, symbol=symbol.strip().upper(), exchange=exchange.upper(),
                       interval=output, source_interval=iv, status="downloading", bars=0, windows_checked=0, empty_windows=0,
                       requested_start=str(start), requested_end=str(end))
            _jobs[key] = job
            threading.Thread(target=_fetch, args=(key, start, end, not from_date), daemon=True).start()
            return job.copy()
        except Exception:
            _busy.release()
            raise


def read_history(history_id: str, offset: int = 0, limit: int = 0) -> dict:
    """Check download status, broker errors and actual coverage. When ready, page oldest first with limit 1-500
    and next_offset. Default 0 returns metadata only. Use backtest_strategy directly for large datasets."""
    if not 0 <= offset <= 100_000_000 or not 0 <= limit <= 500:
        raise ValueError("Use a nonnegative offset and limit 0-500")
    with _guard:
        path = _path(history_id)
        result = _jobs[history_id].copy()
        if result["status"] == "ready" and limit:
            with closing(sqlite3.connect(path)) as db:
                rows = db.execute("SELECT * FROM bars ORDER BY ts LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            result.update(columns=["timestamp_ist", "open", "high", "low", "close", "volume"], candles=rows,
                          next_offset=offset + len(rows) if offset + len(rows) < result["bars"] else None)
        return result


def backtest_strategy(history_id: str, entry_long: str, exit_long: str, indicators: list[str] | None = None,
                      entry_short: str | None = None, exit_short: str | None = None,
                      from_date: str | None = None, to_date: str | None = None,
                      capital: float = 100000, intraday: bool = False, product: str = "DELIVERY",
                      lot_size: int = 1, slippage_bps: float = 2, stop_loss_pct: float | None = None,
                      take_profit_pct: float | None = None) -> dict:
    """Simulate on ready history without placing orders. Up to 150000 bars per run, use YYYY-MM-DD
    date subsets for larger histories. Example indicators ["ema_9","ema_21"], entry_long
    "ema_9 > ema_21 and ema_9_prev <= ema_21_prev", exit_long "ema_9 < ema_21".
    OHLCV lowercase, comparisons, and/or, tod HHMM. Fills next open. Costs approximate.
    Set product DELIVERY/INTRADAY/FUTURES/OPTIONS, lot_size and intraday appropriately."""
    specs = indicators or []
    if len(specs) > 6 or any(not re.fullmatch(r"[a-z]{2,12}(?:_[0-9]{1,3}){0,3}", s) for s in specs):
        raise ValueError("Use up to six indicators with integer periods up to 999")
    if any(len(rule or "") > 300 for rule in (entry_long, exit_long, entry_short, exit_short)):
        raise ValueError("Each rule must be under 301 characters")
    if not 0 < capital <= 1e12 or not 1 <= lot_size <= 1000000 or not 0 <= slippage_bps < 10000:
        raise ValueError("Invalid capital, lot size or slippage")
    if not _busy.acquire(False):
        raise ValueError("A download or backtest is running. Retry later.")
    try:
        path = _path(history_id)
        job = _jobs[history_id]
        if job["status"] != "ready":
            raise ValueError("History must be ready")
        start = _date(from_date or job["requested_start"])
        end = _date(to_date or job["requested_end"])
        args = (str(start), str(end + _DAY))
        with closing(sqlite3.connect(path)) as db:
            query = " FROM bars WHERE ts >= ? AND ts < ?"
            count = db.execute("SELECT count(*)" + query, args).fetchone()[0]
            if not 2 <= count <= _MAX_BARS:
                raise ValueError(f"{count} bars selected. Choose dates covering 2 to {_MAX_BARS} bars.")
            df = pd.read_sql_query("SELECT *" + query + " ORDER BY ts", db, params=args, index_col="ts", parse_dates=["ts"])
        result = backtest.run(df, entry_long, exit_long, entry_short, exit_short, specs,
                              capital=capital, intraday=intraday, product=product, lot_size=lot_size,
                              slippage_bps=slippage_bps, stop_loss_pct=stop_loss_pct,
                              take_profit_pct=take_profit_pct)
        return dict(symbol=job["symbol"], interval=job["interval"], **result)
    finally:
        _busy.release()
