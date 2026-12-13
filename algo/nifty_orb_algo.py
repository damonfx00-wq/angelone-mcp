"""
NIFTY Opening Range Breakout auto-algo (Angel One SmartAPI).

    PAPER mode (default): reads live market data, simulates fills, writes a trade journal. No orders sent.
    LIVE mode           : sends real orders. Needs --mode live, --i-accept-live-risk AND
                          ANGEL_ENABLE_TRADING=true in .env. Paper-trade first.
    REPLAY mode         : runs the exact same strategy code on a saved 1-min CSV to check it matches
                          the backtest.

Strategy (see NIFTY_ORB_Strategy.md):
    1. Opening range = high/low of 9:15-9:29 1-min candles. Midpoint = (H+L)/2.
    2. 9:30-11:30: a 1-min candle CLOSES above range high (long) / below range low (short)
       with ADX(14, 1-min) >= 25  -> enter at market right after that candle closes.
    3. Stop = range midpoint (default) or N x ATR(14) of 15-min candles.
       Target = 6 x 15-min ATR (default; 0 = no target).
    4. Exit at 15:15 if neither hit. Max 1 trade per day.

Run (from D:\\script\\mcp\\angelone-mcp):
    uv run python algo\\nifty_orb_algo.py                       # paper, today
    uv run python algo\\nifty_orb_algo.py --tp 0                # paper, no target (pure hold)
    uv run python algo\\nifty_orb_algo.py --replay data\\candles\\<file>.csv
Emergency stop: create a file named STOP in the algo folder -> no new entries, open position closed.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from angelone_mcp import instruments, market  # noqa: E402
from angelone_mcp.backtest import side_cost  # noqa: E402
from angelone_mcp.client import AngelError, session, trading_enabled  # noqa: E402
from angelone_mcp.indicators import adx as adx_fn  # noqa: E402
from angelone_mcp.indicators import rma, true_range  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(exist_ok=True)
JOURNAL = HERE / "orb_trades.csv"
STOP_FILE = HERE / "STOP"

DEFAULTS = dict(
    underlying="NIFTY",
    lots=1,
    or_minutes=15,          # opening range length
    adx_len=14,
    adx_min=25.0,
    last_entry=1130,        # last signal candle (HHMM)
    squareoff=1515,
    sl="mid",               # "mid" | "or" | float multiple of 15-min ATR
    tp=6.0,                 # multiple of 15-min ATR; 0 = no target, hold to squareoff
    atr15_len=14,
    max_trades_per_day=1,
    daily_max_loss=12000.0,  # Rs; closes position & stops for the day if MTM loss exceeds this
    slippage_bps=1.0,       # paper-fill slippage per side
    roll_days=1,            # switch to next-month contract when expiry is within this many days
    poll_secs=2.0,
)

log = logging.getLogger("orb")


# ----------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------
def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def hhmm(ts: datetime) -> int:
    return ts.hour * 100 + ts.minute


def add_minutes_hhmm(base_min: int, add: int) -> int:
    m = base_min + add
    return (m // 60) * 100 + m % 60


def setup_logging(tag: str) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    fh = logging.FileHandler(LOG_DIR / f"orb_{tag}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


def costs_for(entry: float, exit_: float, qty: int, side: int) -> float:
    buy_px, sell_px = (entry, exit_) if side == 1 else (exit_, entry)
    return side_cost(buy_px * qty, True, "FUTURES") + side_cost(sell_px * qty, False, "FUTURES")


def round_tick(px: float, tick: float = 0.1) -> float:
    return round(round(px / tick) * tick, 2)


# ----------------------------------------------------------------------------------------------
# strategy core (shared by paper / live / replay)
# ----------------------------------------------------------------------------------------------
@dataclass
class Position:
    side: int
    qty: int
    entry: float
    stop: float
    target: float | None
    entry_time: str
    atr15: float
    adx_at_signal: float
    sl_order: str | None = None
    tgt_order: str | None = None


class ORB:
    def __init__(self, cfg: dict, lot_size: int, mode: str, symbol: str):
        self.cfg, self.mode, self.symbol = cfg, mode, symbol
        self.qty = int(cfg["lots"]) * int(lot_size)
        self.or_end = add_minutes_hhmm(9 * 60 + 15, cfg["or_minutes"])          # first tradable bar, e.g. 930
        self.or_last_bar = add_minutes_hhmm(9 * 60 + 15, cfg["or_minutes"] - 1)  # e.g. 929
        self.trades: list[dict] = []
        self.new_day(None)

    def new_day(self, d) -> None:
        self.day = d
        self.orh = self.orl = self.mid = None
        self.pos: Position | None = None
        self.trades_today = 0
        self.day_pnl = 0.0
        self.done = False

    # -- opening range ----------------------------------------------------------
    def try_set_range(self, today: pd.DataFrame) -> bool:
        """today: completed 1-min bars of the session with a 'tod' column."""
        if self.orh is not None:
            return True
        if today.empty or today.tod.max() < self.or_last_bar:
            return False
        orw = today[today.tod < self.or_end]
        if len(orw) < self.cfg["or_minutes"] * 0.8:
            log.warning("Opening range incomplete (%d bars) - no trading today", len(orw))
            self.done = True
            return False
        self.orh, self.orl = float(orw.high.max()), float(orw.low.min())
        self.mid = (self.orh + self.orl) / 2
        log.info("OPENING RANGE  high=%.2f  low=%.2f  mid=%.2f  width=%.1f pts",
                 self.orh, self.orl, self.mid, self.orh - self.orl)
        return True

    # -- entry --------------------------------------------------------------------
    def signal(self, tod: int, close: float, adx: float) -> int:
        if self.done or self.pos is not None or self.orh is None:
            return 0
        if self.trades_today >= self.cfg["max_trades_per_day"] or tod > self.cfg["last_entry"]:
            return 0
        if tod < self.or_end or adx is None or np.isnan(adx) or adx < self.cfg["adx_min"]:
            return 0
        if close > self.orh:
            return 1
        if close < self.orl:
            return -1
        return 0

    def stop_target(self, side: int, entry: float, atr15: float) -> tuple[float, float | None] | None:
        sl = self.cfg["sl"]
        if sl == "mid":
            stop = self.mid
        elif sl == "or":
            stop = self.orl if side == 1 else self.orh
        else:
            stop = entry - side * float(sl) * atr15
        if (entry - stop) * side <= 0:
            return None
        tp = float(self.cfg["tp"])
        target = entry + side * tp * atr15 if tp else None
        return stop, target

    def open_position(self, side: int, fill: float, atr15: float, adx: float, ts: str) -> Position | None:
        st = self.stop_target(side, fill, atr15)
        if st is None:
            log.info("Skip: entry %.2f already beyond stop", fill)
            return None
        stop, target = st
        self.pos = Position(side, self.qty, fill, stop, target, ts, atr15, adx)
        self.trades_today += 1
        log.info("ENTRY %s %d @ %.2f | stop %.2f (risk %.1f pts = Rs %.0f) | target %s | ADX %.1f ATR15 %.1f",
                 "LONG" if side == 1 else "SHORT", self.qty, fill, stop, abs(fill - stop),
                 abs(fill - stop) * self.qty, f"{target:.2f}" if target else "none (hold to 15:15)", adx, atr15)
        return self.pos

    # -- exits --------------------------------------------------------------------
    def exit_on_bar(self, o: float, h: float, l: float, c: float, tod: int) -> tuple[float, str] | None:
        """Replay: same intrabar rules as the backtest (stop checked before target)."""
        p = self.pos
        if p.side == 1:
            if l <= p.stop:
                return min(o, p.stop), "stop"
            if p.target and h >= p.target:
                return max(o, p.target), "target"
        else:
            if h >= p.stop:
                return max(o, p.stop), "stop"
            if p.target and l <= p.target:
                return min(o, p.target), "target"
        if tod >= self.cfg["squareoff"]:
            return c, "eod"
        return None

    def exit_on_ltp(self, ltp: float, tod: int) -> tuple[float, str] | None:
        """Paper: tick-level check on last traded price."""
        p = self.pos
        if (p.side == 1 and ltp <= p.stop) or (p.side == -1 and ltp >= p.stop):
            return ltp, "stop"
        if p.target and ((p.side == 1 and ltp >= p.target) or (p.side == -1 and ltp <= p.target)):
            return p.target, "target"
        if tod >= self.cfg["squareoff"]:
            return ltp, "eod"
        return None

    def mtm(self, ltp: float) -> float:
        return (ltp - self.pos.entry) * self.pos.side * self.pos.qty

    def close_position(self, exit_px: float, reason: str, ts: str) -> dict:
        p = self.pos
        gross = (exit_px - p.entry) * p.side * p.qty
        cost = costs_for(p.entry, exit_px, p.qty, p.side)
        tr = dict(date=str(self.day), mode=self.mode, symbol=self.symbol, side="LONG" if p.side == 1 else "SHORT",
                  qty=p.qty, entry_time=p.entry_time, entry=round(p.entry, 2), stop=round(p.stop, 2),
                  target=round(p.target, 2) if p.target else "", exit_time=ts, exit=round(exit_px, 2),
                  reason=reason, points=round((exit_px - p.entry) * p.side, 2), gross=round(gross, 2),
                  costs=round(cost, 2), net=round(gross - cost, 2), or_high=self.orh, or_low=self.orl,
                  adx=round(p.adx_at_signal, 1), atr15=round(p.atr15, 1))
        self.day_pnl += tr["net"]
        self.trades.append(tr)
        self.pos = None
        if self.trades_today >= self.cfg["max_trades_per_day"]:
            self.done = True
        log.info("EXIT %s @ %.2f  reason=%s  pts=%+.1f  net=Rs %+.0f  (costs %.0f)",
                 tr["side"], exit_px, reason, tr["points"], tr["net"], cost)
        return tr


# ----------------------------------------------------------------------------------------------
# market data
# ----------------------------------------------------------------------------------------------
def pick_contract(cfg: dict, today: date) -> dict:
    df = instruments.load()
    f = df[(df.exch_seg == "NFO") & (df.name_u == cfg["underlying"]) & (df.instrumenttype == "FUTIDX")
           & (df.expiry_dt.dt.date > today + timedelta(days=cfg["roll_days"]))].sort_values("expiry_dt")
    if f.empty:
        raise AngelError("No NIFTY futures contract found in scrip master")
    r = f.iloc[0]
    return dict(symbol=r.symbol, token=str(r.token), lot=int(r.lotsize),
                tick=float(r.tick_size) if r.tick_size and r.tick_size > 0 else 0.1, expiry=r.expiry)


def with_adx(df: pd.DataFrame, n: int) -> pd.DataFrame:
    """Keep only regular-session bars (9:15-15:29; NFO data has extra post-close bars), then ADX."""
    df = df.copy()
    df["tod"] = df.index.hour * 100 + df.index.minute
    df = df[(df.tod >= 915) & (df.tod <= 1529)].copy()
    df["adx"] = adx_fn(df, n)["adx"]
    return df


def atr15_at(symbol: str, signal_bar_ts: pd.Timestamp, n: int) -> float:
    """ATR(n) of the last 15-min candle that was complete when the signal 1-min candle closed."""
    d15 = market.candles(symbol, "NFO", "FIFTEEN_MINUTE", days=25)
    a = rma(true_range(d15), n)
    avail = a[a.index + pd.Timedelta(minutes=14) <= signal_bar_ts]
    return float(avail.iloc[-1])


def ltp(symbol: str) -> float:
    q = market.quotes([symbol], "NFO", "LTP")
    return float(q[0]["ltp"])


# ----------------------------------------------------------------------------------------------
# live order helpers (LIVE mode only)
# ----------------------------------------------------------------------------------------------
class Broker:
    def __init__(self, c: dict):
        self.c = c

    def place(self, txn: str, qty: int, otype: str = "MARKET", price: float = 0, trigger: float = 0) -> str:
        variety = "STOPLOSS" if otype.startswith("STOPLOSS") else "NORMAL"
        params = {"variety": variety, "tradingsymbol": self.c["symbol"], "symboltoken": self.c["token"],
                  "transactiontype": txn, "exchange": "NFO", "ordertype": otype, "producttype": "INTRADAY",
                  "duration": "DAY", "price": str(price), "triggerprice": str(trigger), "squareoff": "0",
                  "stoploss": "0", "quantity": str(qty)}
        resp = session.call("placeOrderFullResponse", params)
        oid = (resp.get("data") or {}).get("orderid") if isinstance(resp, dict) else None
        if not oid:
            raise AngelError(f"Order rejected: {resp}")
        log.info("ORDER SENT %s %s %d %s px=%s trg=%s -> %s", variety, txn, qty, otype, price, trigger, oid)
        return oid

    def status(self, oid: str) -> dict:
        for o in session.data("orderBook") or []:
            if str(o.get("orderid")) == str(oid):
                return o
        return {}

    def wait_fill(self, oid: str, timeout: float = 20) -> float:
        t0 = time.time()
        while time.time() - t0 < timeout:
            o = self.status(oid)
            s = str(o.get("status", "")).lower()
            if s == "complete":
                return float(o.get("averageprice") or 0)
            if s in ("rejected", "cancelled"):
                raise AngelError(f"Order {oid} {s}: {o.get('text')}")
            time.sleep(1)
        raise AngelError(f"Order {oid} not filled in {timeout}s")

    def cancel(self, oid: str | None, variety: str) -> None:
        if not oid:
            return
        try:
            session.call("cancelOrder", oid, variety)
            log.info("CANCELLED %s", oid)
        except Exception as e:  # already filled / cancelled
            log.warning("cancel %s: %s", oid, e)


# ----------------------------------------------------------------------------------------------
# journal / state
# ----------------------------------------------------------------------------------------------
def append_journal(tr: dict) -> None:
    new = not JOURNAL.exists()
    with JOURNAL.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(tr.keys()))
        if new:
            w.writeheader()
        w.writerow(tr)


def state_path(d: date) -> Path:
    return LOG_DIR / f"state_{d:%Y%m%d}.json"


def save_state(s: ORB) -> None:
    state_path(s.day).write_text(json.dumps(dict(
        orh=s.orh, orl=s.orl, mid=s.mid, trades_today=s.trades_today, day_pnl=s.day_pnl, done=s.done,
        pos=asdict(s.pos) if s.pos else None)), encoding="utf-8")


def load_state(s: ORB) -> None:
    p = state_path(s.day)
    if not p.exists():
        return
    d = json.loads(p.read_text(encoding="utf-8"))
    s.orh, s.orl, s.mid = d["orh"], d["orl"], d["mid"]
    s.trades_today, s.day_pnl, s.done = d["trades_today"], d["day_pnl"], d["done"]
    s.pos = Position(**d["pos"]) if d["pos"] else None
    log.info("Restored state from %s (position: %s)", p.name, "OPEN" if s.pos else "none")


# ----------------------------------------------------------------------------------------------
# paper / live loop
# ----------------------------------------------------------------------------------------------
def run_session(cfg: dict, mode: str) -> None:
    today = now_ist().date()
    setup_logging(f"{today:%Y%m%d}_{mode}")
    if today.weekday() >= 5:
        log.info("Weekend - nothing to do.")
        return
    if mode == "live" and not trading_enabled():
        raise SystemExit("LIVE mode needs ANGEL_ENABLE_TRADING=true in .env")

    who = session.login()
    c = pick_contract(cfg, today)
    log.info("Logged in as %s | mode=%s | contract %s (expiry %s, lot %d) | lots=%d | SL=%s TP=%sxATR15",
             who.get("client_code"), mode.upper(), c["symbol"], c["expiry"], c["lot"], cfg["lots"], cfg["sl"],
             cfg["tp"])
    strat = ORB(cfg, c["lot"], mode, c["symbol"])
    strat.new_day(today)
    load_state(strat)
    broker = Broker(c) if mode == "live" else None

    # 1-min history for ADX warm-up (continuous across days, like the backtest)
    hist = market.candles(c["symbol"], "NFO", "ONE_MINUTE",
                          from_date=f"{today - timedelta(days=7):%Y-%m-%d} 09:15",
                          to_date=f"{today - timedelta(days=1):%Y-%m-%d} 15:30")
    hist = hist[hist.index.date < today]
    log.info("Warm-up: %d 1-min bars loaded", len(hist))

    while hhmm(now_ist()) < 915:
        time.sleep(5)

    last_bar_done: pd.Timestamp | None = None
    while True:
        now = now_ist()
        tod = hhmm(now)
        expected = pd.Timestamp(now.replace(second=0, microsecond=0)) - pd.Timedelta(minutes=1)

        # ---- emergency stop file ----
        if STOP_FILE.exists() and not strat.done:
            log.warning("STOP file found - no new entries")
            strat.done = True
            if strat.pos:
                _exit(strat, broker, c, cfg, "manual_stop")
            save_state(strat)

        # ---- once per completed 1-min candle: range + signal ----
        if tod >= 916 and (last_bar_done is None or expected > last_bar_done) and now.second >= 2:
            try:
                bars = market.candles(c["symbol"], "NFO", "ONE_MINUTE", from_date=f"{today:%Y-%m-%d} 09:15",
                                      to_date=now.strftime("%Y-%m-%d %H:%M"))
                bars = bars[bars.index <= expected]
            except AngelError as e:
                bars = pd.DataFrame()
                log.debug("candles: %s", e)
            if (bars.empty or bars.index[-1] < expected) and now.second < 30:
                time.sleep(1)
                continue  # candle not published yet, retry shortly
            if bars.empty:
                if tod >= 935:
                    log.warning("No candles today by 9:35 - holiday or data issue. Exiting.")
                    return
                last_bar_done = expected
            else:
                full = with_adx(pd.concat([hist, bars]), cfg["adx_len"])
                tb = full[full.index.date == today]
                strat.try_set_range(tb)
                last = tb.iloc[-1]
                last_bar_done = expected
                side = strat.signal(int(last.tod), float(last.close), float(last.adx))
                if side:
                    log.info("SIGNAL %s: %s close %.2f %s range %s, ADX %.1f", "LONG" if side == 1 else "SHORT",
                             tb.index[-1].strftime("%H:%M"), last.close, ">" if side == 1 else "<",
                             f"{strat.orh:.2f}" if side == 1 else f"{strat.orl:.2f}", last.adx)
                    a15 = atr15_at(c["symbol"], tb.index[-1], cfg["atr15_len"])
                    _enter(strat, broker, c, cfg, side, a15, float(last.adx))
                save_state(strat)

        # ---- manage open position ----
        if strat.pos:
            px = ltp(c["symbol"])
            if mode == "paper":
                ex = strat.exit_on_ltp(px, tod)
                if ex:
                    slip = cfg["slippage_bps"] / 1e4
                    fill = ex[0] if ex[1] == "target" else ex[0] * (1 - strat.pos.side * slip)
                    append_journal(strat.close_position(fill, ex[1], now.strftime("%H:%M:%S")))
                    save_state(strat)
            else:
                _live_manage(strat, broker, c, cfg, tod)
            if strat.pos and strat.day_pnl + strat.mtm(px) <= -cfg["daily_max_loss"]:
                log.warning("Daily loss limit hit (MTM %.0f) - exiting", strat.mtm(px))
                _exit(strat, broker, c, cfg, "max_loss")
                strat.done = True
                save_state(strat)

        # ---- finished for the day? ----
        if strat.pos is None and (strat.done or tod > cfg["last_entry"]):
            break
        if tod >= 1530:
            break
        time.sleep(cfg["poll_secs"])

    log.info("DAY DONE  trades=%d  net P&L = Rs %+.0f", strat.trades_today, strat.day_pnl)
    if strat.trades_today == 0:
        log.info("No trade today (no breakout with ADX >= %.0f before %d).", cfg["adx_min"], cfg["last_entry"])


def _enter(strat: ORB, broker: Broker | None, c: dict, cfg: dict, side: int, a15: float, adx: float) -> None:
    ts = now_ist().strftime("%H:%M:%S")
    if broker is None:  # paper: fill at LTP + slippage
        px = ltp(c["symbol"]) * (1 + side * cfg["slippage_bps"] / 1e4)
        strat.open_position(side, px, a15, adx, ts)
        return
    # live: check the stop would still be valid before sending
    ref = ltp(c["symbol"])
    if strat.stop_target(side, ref, a15) is None:
        log.info("Skip live entry: price already beyond stop")
        return
    oid = broker.place("BUY" if side == 1 else "SELL", strat.qty)
    fill = broker.wait_fill(oid)
    pos = strat.open_position(side, fill, a15, adx, ts)
    if pos is None:  # filled beyond stop -> flatten immediately
        exit_oid = broker.place("SELL" if side == 1 else "BUY", strat.qty)
        broker.wait_fill(exit_oid)
        return
    opp = "SELL" if side == 1 else "BUY"
    pos.sl_order = broker.place(opp, strat.qty, "STOPLOSS_MARKET", trigger=round_tick(pos.stop, c["tick"]))
    if pos.target:
        pos.tgt_order = broker.place(opp, strat.qty, "LIMIT", price=round_tick(pos.target, c["tick"]))


def _live_manage(strat: ORB, broker: Broker, c: dict, cfg: dict, tod: int) -> None:
    p = strat.pos
    if tod >= cfg["squareoff"]:
        _exit(strat, broker, c, cfg, "eod")
        return
    sl = broker.status(p.sl_order)
    if str(sl.get("status", "")).lower() == "complete":
        broker.cancel(p.tgt_order, "NORMAL")
        append_journal(strat.close_position(float(sl["averageprice"]), "stop", now_ist().strftime("%H:%M:%S")))
        save_state(strat)
        return
    if str(sl.get("status", "")).lower() in ("rejected", "cancelled"):
        log.error("Stop order %s is %s - flattening", p.sl_order, sl.get("status"))
        _exit(strat, broker, c, cfg, "sl_rejected")
        return
    if p.tgt_order:
        tg = broker.status(p.tgt_order)
        if str(tg.get("status", "")).lower() == "complete":
            broker.cancel(p.sl_order, "STOPLOSS")
            append_journal(strat.close_position(float(tg["averageprice"]), "target", now_ist().strftime("%H:%M:%S")))
            save_state(strat)


def _exit(strat: ORB, broker: Broker | None, c: dict, cfg: dict, reason: str) -> None:
    ts = now_ist().strftime("%H:%M:%S")
    if broker is None:
        px = ltp(c["symbol"]) * (1 - strat.pos.side * cfg["slippage_bps"] / 1e4)
    else:
        broker.cancel(strat.pos.sl_order, "STOPLOSS")
        broker.cancel(strat.pos.tgt_order, "NORMAL")
        oid = broker.place("SELL" if strat.pos.side == 1 else "BUY", strat.qty)
        px = broker.wait_fill(oid)
    append_journal(strat.close_position(px, reason, ts))
    save_state(strat)


# ----------------------------------------------------------------------------------------------
# replay (validation against the backtest)
# ----------------------------------------------------------------------------------------------
def run_replay(cfg: dict, csv_path: str, lot: int = 65) -> pd.DataFrame:
    setup_logging("replay")
    log.setLevel(logging.WARNING)
    df = pd.read_csv(csv_path)
    tcol = [x for x in df.columns if x.lower() in ("ts", "timestamp", "date", "datetime")][0]
    df[tcol] = pd.to_datetime(df[tcol])
    df = df.set_index(tcol).sort_index()
    df = with_adx(df, cfg["adx_len"])
    df = df[(df.tod >= 915) & (df.tod <= 1529)]
    b15 = df[["open", "high", "low", "close"]].resample("15min", origin="start_day", offset="15min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    a15 = rma(true_range(b15), cfg["atr15_len"])
    av = pd.DataFrame({"t": a15.index + pd.Timedelta(minutes=14), "a15": a15.values})
    df["a15"] = pd.merge_asof(pd.DataFrame({"t": df.index}), av, on="t", direction="backward").a15.values

    strat = ORB(cfg, lot, "replay", "replay")
    slip = cfg["slippage_bps"] / 1e4
    for d, g in df.groupby(df.index.date):
        strat.new_day(d)
        if not strat.try_set_range(g):
            continue
        r = g[g.tod >= strat.or_end]
        o, h, l, cl = r.open.values, r.high.values, r.low.values, r.close.values
        tods, adx, a = r.tod.values, r.adx.values, r.a15.values
        ts = r.index.strftime("%H:%M").values
        i, n = 0, len(r)
        while i < n - 1:
            if strat.pos is None:
                if strat.done or strat.trades_today >= cfg["max_trades_per_day"] or tods[i] > cfg["last_entry"]:
                    break
                side = strat.signal(int(tods[i]), float(cl[i]), float(adx[i]))
                if side:
                    strat.open_position(side, o[i + 1] * (1 + side * slip), float(a[i]), float(adx[i]), ts[i + 1])
                i += 1
                continue
            ex = strat.exit_on_bar(o[i], h[i], l[i], cl[i], int(tods[i]))
            if ex:
                strat.close_position(ex[0] * (1 - strat.pos.side * slip), ex[1], ts[i])
            i += 1
        if strat.pos is not None:
            strat.close_position(cl[-1] * (1 - strat.pos.side * slip), "eod", ts[-1])

    t = pd.DataFrame(strat.trades)
    if t.empty:
        print("No trades")
        return t
    w, ls = t.net[t.net > 0].sum(), -t.net[t.net <= 0].sum()
    eq = t.net.cumsum()
    t["month"] = pd.to_datetime(t.date).dt.strftime("%Y-%m")
    print(f"REPLAY  {t.date.min()} -> {t.date.max()}  SL={cfg['sl']}  TP={cfg['tp']}xATR15  ADX>={cfg['adx_min']}")
    print(f"  trades {len(t)} | win {100 * (t.net > 0).mean():.1f}% | PF {w / ls:.2f} | net Rs {t.net.sum():,.0f} | "
          f"max DD Rs {(eq - eq.cummax()).min():,.0f} | exits {t.reason.value_counts().to_dict()}")
    print("  monthly:", t.groupby("month").net.sum().round(0).to_dict())
    return t


# ----------------------------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="NIFTY ORB auto-algo")
    ap.add_argument("--mode", choices=["paper", "live"], default="paper")
    ap.add_argument("--i-accept-live-risk", action="store_true", help="required for --mode live")
    ap.add_argument("--lots", type=int, default=DEFAULTS["lots"])
    ap.add_argument("--sl", default=DEFAULTS["sl"], help="'mid', 'or' or ATR15 multiple e.g. 1.0")
    ap.add_argument("--tp", type=float, default=DEFAULTS["tp"], help="ATR15 multiple, 0 = hold to 15:15")
    ap.add_argument("--adx", type=float, default=DEFAULTS["adx_min"])
    ap.add_argument("--max-loss", type=float, default=DEFAULTS["daily_max_loss"])
    ap.add_argument("--replay", help="1-min CSV to replay instead of trading")
    a = ap.parse_args()

    cfg = dict(DEFAULTS)
    cfg.update(lots=a.lots, tp=a.tp, adx_min=a.adx, daily_max_loss=a.max_loss,
               sl=a.sl if a.sl in ("mid", "or") else float(a.sl))
    if a.replay:
        run_replay(cfg, a.replay)
        return
    if a.mode == "live" and not a.i_accept_live_risk:
        raise SystemExit("Refusing LIVE mode without --i-accept-live-risk. Paper-trade first.")
    run_session(cfg, a.mode)


if __name__ == "__main__":
    main()
