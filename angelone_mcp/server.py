"""Angel One SmartAPI MCP server.

Gives an AI assistant (Claude etc.) read access to Indian market data and your Angel One account,
plus indicator, screening and backtesting tools for building strategies. Order placement is
DISABLED unless ANGEL_ENABLE_TRADING=true, and every order needs confirm=true (otherwise preview only).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd
from mcp.server.mcpserver import MCPServer

from . import backtest as bt
from . import instruments, market
from .client import DATA_DIR, AngelError, session, trading_enabled
from .indicators import add_indicators, with_prev
from .open_interest import get_live_oi

mcp = MCPServer(
    name="angelone",
    instructions=(
        "Angel One SmartAPI tools for Indian markets (NSE/BSE/NFO/BFO/MCX/CDS). "
        "Symbols: NSE cash like 'SBIN' or 'SBIN-EQ'; indices 'NIFTY','BANKNIFTY','FINNIFTY','SENSEX'; "
        "derivatives use full trading symbols (find via search_instruments). Times are IST. "
        "Strategy workflow: get_candles/indicator_snapshot to study -> backtest_strategy to test rules -> "
        "optimize_strategy for parameters with out-of-sample check -> scan_symbols for today's setups. "
        "Never place orders unless the user explicitly asks; call place_order with confirm=false first to preview."
    ),
)


mcp.tool()(get_live_oi)


def _records(df: pd.DataFrame, limit: int) -> list[dict]:
    out = df.tail(limit).round(4).reset_index()
    out[out.columns[0]] = out[out.columns[0]].astype(str)
    return out.to_dict("records")


# ---------------------------------------------------------------- account
@mcp.tool()
def login_status() -> dict:
    """Log in (TOTP) if needed and return profile basics, plus whether live trading is enabled."""
    info = session.login() if not session.logged_in() else {"client_code": session.client_code}
    return {**info, "trading_enabled": trading_enabled(), "data_dir": str(DATA_DIR),
            "server_time_ist": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


@mcp.tool()
def get_funds() -> dict:
    """Available cash, margin used, collateral etc. (RMS limits)."""
    return session.data("rmsLimit")


@mcp.tool()
def get_holdings() -> Any:
    """Demat holdings with P&L summary (all holdings incl. totals)."""
    return session.data("allholding")


@mcp.tool()
def get_positions() -> Any:
    """Open intraday / F&O positions for today."""
    return session.data("position") or []


@mcp.tool()
def get_order_book() -> Any:
    """Today's orders with status."""
    return session.data("orderBook") or []


@mcp.tool()
def get_trade_book() -> Any:
    """Today's executed trades."""
    return session.data("tradeBook") or []


# ---------------------------------------------------------------- instruments
@mcp.tool()
def search_instruments(query: str, exchange: str | None = None, instrument_type: str | None = None,
                       limit: int = 25) -> list[dict]:
    """Search Angel's scrip master. exchange: NSE, BSE, NFO, BFO, MCX, CDS.
    instrument_type: '' (cash), FUTIDX, FUTSTK, OPTIDX, OPTSTK, FUTCOM, OPTFUT, AMXIDX (index).
    Example: query='NIFTY', exchange='NFO', instrument_type='FUTIDX'."""
    return instruments.search(query, exchange, instrument_type, limit)


@mcp.tool()
def list_expiries(underlying: str, kind: str = "OPT") -> list[str]:
    """Upcoming expiries for an underlying (e.g. NIFTY, BANKNIFTY, RELIANCE). kind: OPT or FUT. Use FUT for MCX GOLDM, SILVERM, CRUDEOILM or NATGASMINI."""
    return instruments.expiries(underlying, kind)


# ---------------------------------------------------------------- market data
@mcp.tool()
def get_quotes(symbols: list[str], exchange: str = "NSE", mode: str = "FULL") -> list[dict]:
    """Live quotes. MCX mini roots select the nearest future. Other symbols like ['SBIN','INFY'] or mixed ['NSE:SBIN','NFO:NIFTY26NOV26FUT','NSE:NIFTY'].
    mode: LTP, OHLC or FULL (FULL includes volume, OI, 52w range, circuit limits, depth)."""
    return market.quotes(symbols, exchange, mode)


@mcp.tool()
def get_candles(symbol: str, exchange: str = "NSE", interval: str = "ONE_DAY", from_date: str | None = None,
                to_date: str | None = None, days: int | None = None, indicators: list[str] | None = None,
                limit: int = 200, save_csv: bool = False) -> dict:
    """Historical OHLCV candles. GOLDM, SILVERM, CRUDEOILM and NATGASMINI select the nearest MCX future.
    interval: ONE_MINUTE, THREE_MINUTE, FIVE_MINUTE, TEN_MINUTE, FIFTEEN_MINUTE, THIRTY_MINUTE, ONE_HOUR, ONE_DAY
    (or 1m/5m/15m/1h/1d). Dates 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM'. Default range: 365 days daily, 30 days intraday.
    indicators: optional specs like ['ema_20','rsi_14','supertrend_10_3','vwap'].
    Returns last `limit` rows; save_csv=true writes the full series to the data dir and returns the path."""
    df = market.candles(symbol, exchange, interval, from_date, to_date, days)
    if indicators:
        df = add_indicators(df, indicators)
    out: dict[str, Any] = {"symbol": df.attrs.get("symbol", symbol), "interval": market.norm_interval(interval),
                           "rows_total": len(df), "first": str(df.index[0]), "last": str(df.index[-1])}
    if save_csv:
        path = DATA_DIR / "candles" / f"{symbol.upper()}_{exchange.upper()}_{market.norm_interval(interval)}_{df.index[0]:%Y%m%d}_{df.index[-1]:%Y%m%d}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(path)
        out["csv_path"] = str(path)
    out["candles"] = _records(df, limit)
    return out


@mcp.tool()
def indicator_snapshot(symbol: str, exchange: str = "NSE", interval: str = "ONE_DAY", days: int | None = None) -> dict:
    """One-shot technical read of a symbol: trend (EMA 20/50/200, Supertrend, ADX), momentum (RSI, MACD),
    volatility (ATR%, Bollinger %B), volume vs average, 52-bar range position."""
    df = market.candles(symbol, exchange, interval, days=days or (400 if market.norm_interval(interval) == "ONE_DAY" else 20))
    specs = ["ema_20", "ema_50", "ema_200", "rsi_14", "macd_12_26_9", "atr_14", "natr_14", "bb_20_2",
             "supertrend_10_3", "adx_14", "volsma_20", "hhv_52", "llv_52"]
    d = add_indicators(df, specs)
    last, prev = d.iloc[-1], d.iloc[-2]
    c = last["close"]
    return {
        "symbol": df.attrs.get("symbol"), "time": str(d.index[-1]), "close": round(c, 2),
        "change_pct": round(100 * (c / prev["close"] - 1), 2),
        "trend": {
            "above_ema20": bool(c > last["ema_20"]), "above_ema50": bool(c > last["ema_50"]),
            "above_ema200": bool(c > last["ema_200"]) if pd.notna(last["ema_200"]) else None,
            "ema20_gt_ema50": bool(last["ema_20"] > last["ema_50"]),
            "supertrend": "UP" if last["supertrend_10_3_dir"] > 0 else "DOWN",
            "supertrend_level": round(last["supertrend_10_3"], 2),
            "adx": round(last["adx_14"], 1), "+di": round(last["adx_14_pdi"], 1), "-di": round(last["adx_14_ndi"], 1),
        },
        "momentum": {"rsi14": round(last["rsi_14"], 1), "macd": round(last["macd_12_26_9"], 3),
                     "macd_signal": round(last["macd_12_26_9_signal"], 3), "macd_hist": round(last["macd_12_26_9_hist"], 3)},
        "volatility": {"atr14": round(last["atr_14"], 2), "atr_pct": round(last["natr_14"], 2),
                       "bb_pctb": round(last["bb_20_2_pctb"], 2)},
        "volume_vs_20avg": round(last["volume"] / last["volsma_20"], 2) if last["volsma_20"] else None,
        "range_52bars": {"high": round(last["hhv_52"], 2), "low": round(last["llv_52"], 2),
                         "position_pct": round(100 * (c - last["llv_52"]) / (last["hhv_52"] - last["llv_52"]), 1)},
        "levels": {"ema20": round(last["ema_20"], 2), "ema50": round(last["ema_50"], 2),
                   "ema200": round(last["ema_200"], 2) if pd.notna(last["ema_200"]) else None},
    }


@mcp.tool()
def option_chain(underlying: str, expiry: str | None = None, strikes_around_atm: int = 10,
                 spot: float | None = None) -> dict:
    """Option chain with LTP, OI, OI change, volume and net change for strikes around ATM.
    underlying: NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX or a stock (RELIANCE...). expiry like '27NOV2026'
    (default nearest). Also returns PCR (by OI) and max-pain strike for the shown strikes."""
    rows, exp = instruments.option_contracts(underlying, expiry)
    u = underlying.upper()
    if spot is None:
        ex = "BSE" if u in {"SENSEX", "BANKEX"} else "NSE"
        q = market.quotes([u], ex, "LTP")
        spot = float(q[0]["ltp"]) if q else None
    strikes = sorted(rows["strike"].unique())
    atm = min(strikes, key=lambda s: abs(s - spot)) if spot else strikes[len(strikes) // 2]
    ai = strikes.index(atm)
    sel = strikes[max(0, ai - strikes_around_atm): ai + strikes_around_atm + 1]
    rows = rows[rows["strike"].isin(sel)]
    seg = rows["exch_seg"].iloc[0]
    qmap = market.ltp_map({seg: rows["token"].astype(str).tolist()})
    chain: dict[float, dict] = {}
    for _, r in rows.iterrows():
        q = qmap.get(str(r["token"]), {})
        side = r["opt_type"]
        chain.setdefault(r["strike"], {"strike": r["strike"]})[side] = {
            "symbol": r["symbol"], "token": r["token"], "ltp": q.get("ltp"), "oi": q.get("opnInterest"),
            "volume": q.get("tradeVolume"),
            "chg_pct": q.get("percentChange"),
        }
    table = [chain[k] for k in sorted(chain)]
    ce_oi = sum((r.get("CE", {}).get("oi") or 0) for r in table)
    pe_oi = sum((r.get("PE", {}).get("oi") or 0) for r in table)
    pain = {}
    for k in sel:
        pain[k] = sum(((r.get("CE", {}).get("oi") or 0) * max(0, k - r["strike"]) +
                       (r.get("PE", {}).get("oi") or 0) * max(0, r["strike"] - k)) for r in table)
    return {"underlying": u, "expiry": exp, "spot": spot, "atm": atm, "lot_size": int(rows["lotsize"].iloc[0]),
            "pcr_oi": round(pe_oi / ce_oi, 2) if ce_oi else None,
            "max_pain": min(pain, key=pain.get) if pain else None, "chain": table}


@mcp.tool()
def option_greeks(underlying: str, expiry: str) -> Any:
    """Angel's computed greeks + IV for all strikes. underlying e.g. 'NIFTY', expiry 'DDMONYYYY' e.g. '27NOV2026'."""
    return session.data("optionGreek", {"name": underlying.upper(), "expirydate": expiry.upper()})


@mcp.tool()
def market_movers(kind: str = "PercPriceGainers", expiry_type: str = "NEAR") -> Any:
    """F&O derivatives movers. kind: PercPriceGainers, PercPriceLosers, PercOIGainers, PercOILosers.
    expiry_type: NEAR, NEXT, FAR."""
    return session.data("gainersLosers", {"datatype": kind, "expirytype": expiry_type})


@mcp.tool()
def oi_buildup(kind: str = "Long Built Up", expiry_type: str = "NEAR") -> Any:
    """F&O OI buildup. kind: 'Long Built Up', 'Short Built Up', 'Short Covering', 'Long Unwinding'."""
    return session.data("oIBuildup", {"datatype": kind, "expirytype": expiry_type})


@mcp.tool()
def put_call_ratio() -> Any:
    """Put-call ratio for F&O underlyings."""
    return session.data("putCallRatio")


# ---------------------------------------------------------------- strategy research
@mcp.tool()
def backtest_strategy(
    symbol: str,
    entry_long: str | None = None,
    exit_long: str | None = None,
    entry_short: str | None = None,
    exit_short: str | None = None,
    indicators: list[str] | None = None,
    exchange: str = "NSE",
    interval: str = "ONE_DAY",
    from_date: str | None = None,
    to_date: str | None = None,
    days: int | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    atr_stop_mult: float | None = None,
    atr_target_mult: float | None = None,
    trailing_stop: bool = False,
    intraday: bool = False,
    squareoff_time: int = 1515,
    no_entry_after: int = 1500,
    product: str = "DELIVERY",
    capital: float = 100000,
    position_size_pct: float = 100,
    leverage: float = 1.0,
    lot_size: int | None = None,
    slippage_bps: float = 2.0,
    max_bars_in_trade: int | None = None,
    max_trades_per_day: int | None = None,
) -> dict:
    """Backtest a rule-based strategy on Angel historical data with Indian costs (brokerage, STT, exchange,
    SEBI, stamp, GST) and slippage. Signals on bar close, fills at next bar open.

    Rules are pandas expressions over columns: open high low close volume, every indicator spec you list
    (e.g. ema_20, rsi_14, supertrend_10_3 + supertrend_10_3_dir, bb_20_2_upper/_lower/_mid/_pctb,
    macd_12_26_9 + _signal/_hist, adx_14 + _pdi/_ndi, donchian_20_upper/_lower, vwap, stoch_14_3 + _d),
    a 1-bar lag of any column as <col>_prev, and time helpers tod (HHMM int), dow (0=Mon), bar_of_day.
    Use and/or/not. Crossover: 'ema_9 > ema_21 and ema_9_prev <= ema_21_prev'.

    product: DELIVERY, INTRADAY, FUTURES, OPTIONS (cost model). intraday=true squares off at squareoff_time
    and blocks entries after no_entry_after; max_trades_per_day caps entries per session. For F&O set lot_size (auto from scrip master if omitted) and
    leverage (e.g. ~5 for futures margin)."""
    df = market.candles(symbol, exchange, interval, from_date, to_date, days or (1500 if market.norm_interval(interval) == "ONE_DAY" else 60))
    if lot_size is None:
        try:
            lot_size = int(instruments.resolve_data(symbol, exchange).get("lotsize") or 1) if instruments.data_exchange(symbol, exchange) in {"NFO", "BFO", "MCX", "CDS"} else 1
        except AngelError:
            lot_size = 1
    res = bt.run(df, entry_long, exit_long, entry_short, exit_short, indicators, stop_loss_pct, take_profit_pct,
                 atr_stop_mult, atr_target_mult, trailing_stop, intraday, squareoff_time, no_entry_after, product,
                 capital, position_size_pct, leverage, lot_size, slippage_bps, max_bars_in_trade,
                 max_trades_per_day)
    return {"symbol": df.attrs.get("symbol"), "interval": market.norm_interval(interval), **res}


@mcp.tool()
def optimize_strategy(
    symbol: str,
    grid: dict[str, list],
    entry_long: str | None = None,
    exit_long: str | None = None,
    entry_short: str | None = None,
    exit_short: str | None = None,
    indicators: list[str] | None = None,
    exchange: str = "NSE",
    interval: str = "ONE_DAY",
    days: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    train_frac: float = 0.7,
    metric: str = "sharpe",
    top: int = 5,
    min_trades: int = 5,
    product: str = "DELIVERY",
    intraday: bool = False,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    atr_stop_mult: float | None = None,
    capital: float = 100000,
    slippage_bps: float = 2.0,
) -> dict:
    """Grid-search strategy parameters on the first train_frac of data, then report the top `top` sets on the
    unseen remainder (out-of-sample). Use {placeholders} in rules/indicators, e.g.
      grid={'fast':[9,13,20],'slow':[34,50,100]}, indicators=['ema_{fast}','ema_{slow}'],
      entry_long='ema_{fast} > ema_{slow} and ema_{fast}_prev <= ema_{slow}_prev', exit_long='ema_{fast} < ema_{slow}'.
    Grid keys may also be numeric args directly (stop_loss_pct, take_profit_pct, atr_stop_mult).
    metric: sharpe, cagr_pct, total_return_pct, profit_factor, calmar, sortino."""
    df = market.candles(symbol, exchange, interval, from_date, to_date, days or (2000 if market.norm_interval(interval) == "ONE_DAY" else 90))
    return {"symbol": df.attrs.get("symbol"), **bt.optimize(
        df, grid, train_frac, metric, top, min_trades,
        entry_long=entry_long, exit_long=exit_long, entry_short=entry_short, exit_short=exit_short,
        indicators=indicators or [], product=product, intraday=intraday, stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct, atr_stop_mult=atr_stop_mult, capital=capital, slippage_bps=slippage_bps)}


@mcp.tool()
def scan_symbols(symbols: list[str], condition: str, indicators: list[str] | None = None, exchange: str = "NSE",
                 interval: str = "ONE_DAY", days: int | None = None, show: list[str] | None = None) -> dict:
    """Screen a list of symbols: evaluate `condition` (same rule syntax as backtest_strategy) on the latest
    completed bar. Returns matches with close and requested `show` columns.
    Example: symbols=['RELIANCE','TCS','HDFCBANK'], indicators=['ema_50','rsi_14','volsma_20'],
    condition='close > ema_50 and rsi_14 > 55 and volume > 1.5*volsma_20'.
    Note: historical API is ~3 req/s, so 50 symbols takes ~20s."""
    matches, errors, checked = [], {}, 0
    for s in symbols:
        try:
            df = market.candles(s, exchange, interval, days=days or (300 if market.norm_interval(interval) == "ONE_DAY" else 10))
            d = bt.prepare(df, indicators)
            hit = bool(bt._eval(d, condition)[-1])
            checked += 1
            if hit:
                row = d.iloc[-1]
                item = {"symbol": s, "time": str(d.index[-1]), "close": round(row["close"], 2)}
                for col in (show or indicators or []):
                    if col in d.columns:
                        item[col] = round(float(row[col]), 3)
                matches.append(item)
        except Exception as exc:  # keep scanning other symbols
            errors[s] = str(exc)[:200]
    return {"checked": checked, "matched": len(matches), "matches": matches, "errors": errors}


@mcp.tool()
def estimate_costs(price: float, quantity: int, product: str = "DELIVERY") -> dict:
    """Approximate round-trip charges (buy + sell at the same price) using the backtester's cost model."""
    t = price * quantity
    buy, sell = bt.side_cost(t, True, product.upper()), bt.side_cost(t, False, product.upper())
    return {"turnover_per_side": round(t, 2), "buy_side": round(buy, 2), "sell_side": round(sell, 2),
            "round_trip": round(buy + sell, 2), "breakeven_move_pct": round(100 * (buy + sell) / t, 4)}


# ---------------------------------------------------------------- orders (guarded)
def _guard(confirm: bool, preview: dict) -> dict | None:
    if not trading_enabled():
        return {"status": "BLOCKED", "reason": "Trading disabled. Set ANGEL_ENABLE_TRADING=true in .env to allow orders.",
                "preview": preview}
    if not confirm:
        return {"status": "PREVIEW", "reason": "Not sent. Re-call with confirm=true after the user approves.",
                "preview": preview}
    return None


@mcp.tool()
def place_order(symbol: str, transaction_type: str, quantity: int, exchange: str = "NSE",
                order_type: str = "MARKET", product_type: str = "DELIVERY", price: float = 0,
                trigger_price: float = 0, variety: str = "NORMAL", duration: str = "DAY",
                confirm: bool = False) -> dict:
    """Place an order. ALWAYS call first with confirm=false to show the preview, and only confirm when the
    user has explicitly approved this exact order.
    transaction_type: BUY/SELL. order_type: MARKET, LIMIT, STOPLOSS_LIMIT, STOPLOSS_MARKET.
    product_type: DELIVERY, INTRADAY, CARRYFORWARD (F&O overnight), MARGIN. variety: NORMAL, STOPLOSS, AMO.
    quantity is in shares/units (for F&O must be a multiple of lot size)."""
    inst = instruments.resolve(symbol, exchange)
    lot = int(inst.get("lotsize") or 1)
    if quantity <= 0 or quantity % lot:
        raise AngelError(f"Quantity {quantity} must be a positive multiple of lot size {lot}")
    if order_type.upper().startswith("STOPLOSS") and variety.upper() == "NORMAL":
        variety = "STOPLOSS"
    params = {
        "variety": variety.upper(), "tradingsymbol": inst["symbol"], "symboltoken": str(inst["token"]),
        "transactiontype": transaction_type.upper(), "exchange": inst["exch_seg"], "ordertype": order_type.upper(),
        "producttype": product_type.upper(), "duration": duration.upper(), "price": str(price),
        "triggerprice": str(trigger_price), "squareoff": "0", "stoploss": "0", "quantity": str(quantity),
    }
    blocked = _guard(confirm, params)
    if blocked:
        return blocked
    resp = session.call("placeOrderFullResponse", params)
    return {"status": "SENT", "response": resp}


@mcp.tool()
def modify_order(order_id: str, symbol: str, quantity: int, exchange: str = "NSE", order_type: str = "LIMIT",
                 product_type: str = "DELIVERY", price: float = 0, trigger_price: float = 0,
                 variety: str = "NORMAL", duration: str = "DAY", confirm: bool = False) -> dict:
    """Modify an open order (same safety rules as place_order)."""
    inst = instruments.resolve(symbol, exchange)
    params = {"variety": variety.upper(), "orderid": order_id, "ordertype": order_type.upper(),
              "producttype": product_type.upper(), "duration": duration.upper(), "price": str(price),
              "triggerprice": str(trigger_price), "quantity": str(quantity), "tradingsymbol": inst["symbol"],
              "symboltoken": str(inst["token"]), "exchange": inst["exch_seg"]}
    blocked = _guard(confirm, params)
    if blocked:
        return blocked
    return {"status": "SENT", "response": session.call("modifyOrder", params)}


@mcp.tool()
def cancel_order(order_id: str, variety: str = "NORMAL", confirm: bool = False) -> dict:
    """Cancel an open order (same safety rules as place_order)."""
    blocked = _guard(confirm, {"order_id": order_id, "variety": variety})
    if blocked:
        return blocked
    return {"status": "SENT", "response": session.call("cancelOrder", order_id, variety.upper())}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
