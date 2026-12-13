"""Bar-by-bar backtester for rule-based strategies on Indian markets.

Rules are pandas expressions over OHLCV + indicator columns (+ `<col>_prev` lags, `tod`, `dow`,
`bar_of_day`). Signals are evaluated on bar close and filled at the NEXT bar's open (no lookahead).
Stops/targets are checked intrabar with high/low (stop assumed hit first when both touch).
"""
from __future__ import annotations

import ast
import itertools
import math
import re

import numpy as np
import pandas as pd

from .indicators import add_indicators, with_prev

# ---------------------------------------------------------------------------
# Approximate Indian transaction costs (per side). Verify against Angel One's current tariff;
# statutory rates change with budgets. Fractions of turnover.
# ---------------------------------------------------------------------------
COSTS = {
    "DELIVERY": dict(brok_pct=0.001, brok_cap=20.0, stt_buy=0.001, stt_sell=0.001, exch=0.0000297, stamp_buy=0.00015),
    "INTRADAY": dict(brok_pct=0.0003, brok_cap=20.0, stt_buy=0.0, stt_sell=0.00025, exch=0.0000297, stamp_buy=0.00003),
    "FUTURES": dict(brok_pct=0.0003, brok_cap=20.0, stt_buy=0.0, stt_sell=0.0002, exch=0.0000173, stamp_buy=0.00002),
    "OPTIONS": dict(brok_pct=1.0, brok_cap=20.0, stt_buy=0.0, stt_sell=0.001, exch=0.0003503, stamp_buy=0.00003),
}
SEBI = 0.000001
GST = 0.18


def side_cost(turnover: float, is_buy: bool, product: str) -> float:
    c = COSTS[product]
    brok = min(c["brok_cap"], turnover * c["brok_pct"])
    exch, sebi = turnover * c["exch"], turnover * SEBI
    stt = turnover * (c["stt_buy"] if is_buy else c["stt_sell"])
    stamp = turnover * c["stamp_buy"] if is_buy else 0.0
    return brok + exch + sebi + stt + stamp + GST * (brok + exch + sebi)


def _eval(df: pd.DataFrame, expr: str | None) -> np.ndarray:
    if not expr or not expr.strip():
        return np.zeros(len(df), dtype=bool)
    # Remote callers may use column expressions, never Python calls or attributes.
    tree = ast.parse(expr.strip(), mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Expression, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare,
                                 ast.Name, ast.Load, ast.Constant, ast.And, ast.Or, ast.Not,
                                 ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.USub, ast.UAdd,
                                 ast.BitAnd, ast.BitOr, ast.Invert, ast.Eq, ast.NotEq, ast.Lt,
                                 ast.LtE, ast.Gt, ast.GtE)):
            raise ValueError("Use only column names, numbers, comparisons, arithmetic and logical operators")
        if isinstance(node, ast.Name) and node.id not in df.columns:
            raise ValueError(f"Unknown rule column: {node.id}")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise ValueError("Only numeric and boolean literals are supported")
    # Allow python-style and/or/not.
    e = re.sub(r"\band\b", "&", expr)
    e = re.sub(r"\bor\b", "|", e)
    e = re.sub(r"\bnot\b", "~", e)
    try:
        res = df.eval(e)
    except Exception as exc:
        cols = sorted(c for c in df.columns if not c.endswith("_prev"))
        raise ValueError(f"Cannot evaluate rule '{expr}': {exc}. Available columns: {cols} (+ <col>_prev)") from exc
    return np.asarray(pd.Series(res, index=df.index).fillna(False), dtype=bool)


def prepare(df: pd.DataFrame, indicators: list[str] | None) -> pd.DataFrame:
    return with_prev(add_indicators(df, indicators or []))


def run(
    df: pd.DataFrame,
    entry_long: str | None = None,
    exit_long: str | None = None,
    entry_short: str | None = None,
    exit_short: str | None = None,
    indicators: list[str] | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    atr_stop_mult: float | None = None,
    atr_target_mult: float | None = None,
    trailing_stop: bool = False,
    intraday: bool = False,
    squareoff_time: int = 1515,
    no_entry_after: int = 1500,
    product: str = "DELIVERY",
    capital: float = 100000.0,
    position_size_pct: float = 100.0,
    leverage: float = 1.0,
    lot_size: int = 1,
    slippage_bps: float = 2.0,
    max_bars_in_trade: int | None = None,
    max_trades_per_day: int | None = None,
    trades_to_return: int = 15,
) -> dict:
    product = product.upper()
    if product not in COSTS:
        raise ValueError(f"product must be one of {list(COSTS)}")
    need_atr = atr_stop_mult or atr_target_mult
    specs = list(indicators or []) + (["atr_14"] if need_atr else [])
    d = prepare(df, specs)
    el, xl, es, xs = (_eval(d, entry_long), _eval(d, exit_long), _eval(d, entry_short), _eval(d, exit_short))

    o, h, l, c = (d[k].to_numpy() for k in ("open", "high", "low", "close"))
    atrv = d["atr_14"].to_numpy() if need_atr else None
    tod = d["tod"].to_numpy()
    day = d.index.normalize()
    last_of_day = np.r_[day[1:] != day[:-1], True]
    n = len(d)
    slip = slippage_bps / 1e4

    equity = capital
    eq_curve = np.empty(n)
    pos = 0  # +qty long, -qty short
    entry_px = stop = target = 0.0
    entry_i = 0
    entry_cost = 0.0
    pending: int | None = None  # +1 enter long, -1 enter short, 0 flatten
    trades: list[dict] = []
    day_trades: dict = {}

    def close_pos(i: int, px: float, reason: str) -> None:
        nonlocal pos, equity
        side = 1 if pos > 0 else -1
        fill = px * (1 - slip * side)
        qty = abs(pos)
        cost = side_cost(fill * qty, is_buy=side < 0, product=product)
        pnl = side * (fill - entry_px) * qty - cost - entry_cost
        equity += side * (fill - entry_px) * qty - cost
        trades.append({
            "side": "LONG" if side > 0 else "SHORT", "entry_time": str(d.index[entry_i]), "exit_time": str(d.index[i]),
            "entry": round(float(entry_px), 2), "exit": round(float(fill), 2), "qty": int(qty), "pnl": round(float(pnl), 2),
            "ret_pct": round(float(100 * side * (fill / entry_px - 1)), 3), "bars": int(i - entry_i), "reason": reason,
        })
        pos = 0

    def open_pos(i: int, direction: int) -> None:
        nonlocal pos, entry_px, stop, target, entry_i, entry_cost, equity
        fill = o[i] * (1 + slip * direction)
        alloc = equity * position_size_pct / 100 * leverage
        qty = int(alloc // (fill * lot_size)) * lot_size
        if qty <= 0:
            return
        day_trades[day[i]] = day_trades.get(day[i], 0) + 1
        entry_cost = side_cost(fill * qty, is_buy=direction > 0, product=product)
        equity -= entry_cost
        pos, entry_px, entry_i = direction * qty, fill, i
        a = atrv[i - 1] if atrv is not None and i > 0 else np.nan
        stops = []
        if stop_loss_pct:
            stops.append(fill * (1 - direction * stop_loss_pct / 100))
        if atr_stop_mult and not np.isnan(a):
            stops.append(fill - direction * atr_stop_mult * a)
        # Use the tighter of the configured stops.
        stop = (max(stops) if direction > 0 else min(stops)) if stops else np.nan
        tgts = []
        if take_profit_pct:
            tgts.append(fill * (1 + direction * take_profit_pct / 100))
        if atr_target_mult and not np.isnan(a):
            tgts.append(fill + direction * atr_target_mult * a)
        target = (min(tgts) if direction > 0 else max(tgts)) if tgts else np.nan

    for i in range(n):
        # 1) fills scheduled from previous bar's close
        if pending is not None:
            if pos and (pending == 0 or np.sign(pending) != np.sign(pos)):
                close_pos(i, o[i], "signal")
            if pending in (1, -1) and pos == 0:
                open_pos(i, pending)
            pending = None

        # 2) intrabar stop / target / trailing
        if pos:
            side = 1 if pos > 0 else -1
            if not np.isnan(stop) and (l[i] <= stop if side > 0 else h[i] >= stop):
                px = min(o[i], stop) if side > 0 else max(o[i], stop)  # gap-through fills at open
                close_pos(i, px, "stop")
            elif not np.isnan(target) and (h[i] >= target if side > 0 else l[i] <= target):
                px = max(o[i], target) if side > 0 else min(o[i], target)
                close_pos(i, px, "target")
            elif trailing_stop and not np.isnan(stop):
                if atr_stop_mult and atrv is not None and not np.isnan(atrv[i]):
                    new = c[i] - side * atr_stop_mult * atrv[i]
                else:
                    new = c[i] * (1 - side * (stop_loss_pct or 0) / 100)
                stop = max(stop, new) if side > 0 else min(stop, new)

        # 3) time-based exits
        if pos and intraday and (tod[i] >= squareoff_time or last_of_day[i]):
            close_pos(i, c[i], "squareoff")
        if pos and max_bars_in_trade and i - entry_i >= max_bars_in_trade:
            close_pos(i, c[i], "time")

        # 4) signals at close -> act next bar
        if i < n - 1:
            can_enter = not intraday or (tod[i] < no_entry_after and not last_of_day[i])
            if max_trades_per_day and day_trades.get(day[i], 0) >= max_trades_per_day:
                can_enter = False
            if pos > 0 and (xl[i] or (es[i] and can_enter)):
                pending = -1 if (es[i] and can_enter) else 0
            elif pos < 0 and (xs[i] or (el[i] and can_enter)):
                pending = 1 if (el[i] and can_enter) else 0
            elif pos == 0 and can_enter:
                if el[i]:
                    pending = 1
                elif es[i]:
                    pending = -1

        mtm = (c[i] - entry_px) * pos if pos else 0.0
        eq_curve[i] = equity + mtm

    if pos:
        close_pos(n - 1, c[-1], "end")
        eq_curve[-1] = equity

    return _metrics(d, eq_curve, trades, capital, trades_to_return)


def _bars_per_year(idx: pd.DatetimeIndex) -> float:
    days = pd.Series(idx.normalize()).value_counts()
    per_day = float(days.median()) if len(days) else 1.0
    return 252 * max(per_day, 1.0)


def _metrics(d: pd.DataFrame, eq: np.ndarray, trades: list[dict], capital: float, k: int) -> dict:
    eq_s = pd.Series(eq, index=d.index)
    rets = eq_s.pct_change().fillna(0)
    years = max((d.index[-1] - d.index[0]).days / 365.25, 1 / 365)
    final = float(eq_s.iloc[-1])
    peak = eq_s.cummax()
    dd = (eq_s / peak - 1)
    bpy = _bars_per_year(d.index)
    sharpe = float(rets.mean() / rets.std() * math.sqrt(bpy)) if rets.std() > 0 else 0.0
    downside = rets[rets < 0].std()
    sortino = float(rets.mean() / downside * math.sqrt(bpy)) if downside and downside > 0 else 0.0
    pnls = np.array([t["pnl"] for t in trades]) if trades else np.array([])
    wins, losses = pnls[pnls > 0], pnls[pnls <= 0]
    cagr = (final / capital) ** (1 / years) - 1 if final > 0 else -1.0
    max_dd = float(dd.min())
    bh = float(d["close"].iloc[-1] / d["open"].iloc[0] - 1)
    in_mkt = sum(t["bars"] for t in trades) / max(len(d), 1)

    yearly = eq_s.resample("YE").last()
    yearly = (yearly / yearly.shift().fillna(capital) - 1).round(4)
    reasons = pd.Series([t["reason"] for t in trades]).value_counts().to_dict() if trades else {}

    return {
        "period": f"{d.index[0]} -> {d.index[-1]}",
        "bars": len(d),
        "final_equity": round(final, 2),
        "total_return_pct": round(100 * (final / capital - 1), 2),
        "cagr_pct": round(100 * cagr, 2),
        "buy_hold_return_pct": round(100 * bh, 2),
        "max_drawdown_pct": round(100 * max_dd, 2),
        "calmar": round(cagr / abs(max_dd), 2) if max_dd < 0 else None,
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "trades": len(trades),
        "win_rate_pct": round(100 * len(wins) / len(pnls), 1) if len(pnls) else 0,
        "profit_factor": round(float(wins.sum() / abs(losses.sum())), 2) if len(losses) and losses.sum() != 0 else None,
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0,
        "expectancy_per_trade": round(float(pnls.mean()), 2) if len(pnls) else 0,
        "avg_bars_in_trade": round(float(np.mean([t["bars"] for t in trades])), 1) if trades else 0,
        "exposure_pct": round(100 * in_mkt, 1),
        "exit_reasons": reasons,
        "yearly_returns": {str(i.year): float(v) for i, v in yearly.items()},
        "last_trades": trades[-k:] if k else [],
    }


# ---------------------------------------------------------------------------
# Parameter optimisation with out-of-sample check
# ---------------------------------------------------------------------------
def _fill(obj, params: dict):
    if isinstance(obj, str):
        return obj.format(**params)
    if isinstance(obj, list):
        return [_fill(x, params) for x in obj]
    return obj


def optimize(df: pd.DataFrame, grid: dict[str, list], train_frac: float = 0.7, metric: str = "sharpe",
             top: int = 5, min_trades: int = 5, max_combos: int = 300, **kwargs) -> dict:
    keys = list(grid)
    combos = list(itertools.product(*(grid[k] for k in keys)))
    if len(combos) > max_combos:
        raise ValueError(f"{len(combos)} combinations > max_combos={max_combos}; shrink the grid")
    split = int(len(df) * train_frac)
    train, test = df.iloc[:split], df.iloc[split:]
    templated = {k: v for k, v in kwargs.items() if isinstance(v, (str, list))}
    fixed = {k: v for k, v in kwargs.items() if k not in templated}
    rows = []
    for combo in combos:
        p = dict(zip(keys, combo))
        args = {**fixed, **{k: _fill(v, p) for k, v in templated.items()}, "trades_to_return": 0}
        # Numeric parameters can also be grid keys directly (e.g. stop_loss_pct).
        for k in keys:
            if k in run.__code__.co_varnames[: run.__code__.co_argcount]:
                args[k] = p[k]
        try:
            r = run(train, **args)
        except Exception as exc:
            rows.append({"params": p, "error": str(exc)})
            continue
        if r["trades"] >= min_trades:
            rows.append({"params": p, "args": args, "train": r})
    ok = [r for r in rows if "train" in r]
    ok.sort(key=lambda r: (r["train"].get(metric) or -1e9), reverse=True)
    keep = ("total_return_pct", "cagr_pct", "max_drawdown_pct", "sharpe", "profit_factor", "win_rate_pct", "trades")
    best = []
    for r in ok[:top]:
        t = run(test, **r["args"]) if len(test) > 50 else None
        best.append({
            "params": r["params"],
            "train": {k: r["train"][k] for k in keep},
            "test": {k: t[k] for k in keep} if t else None,
        })
    return {
        "combos_tested": len(combos), "valid": len(ok),
        "train_period": f"{train.index[0]} -> {train.index[-1]}",
        "test_period": f"{test.index[0]} -> {test.index[-1]}" if len(test) else None,
        "ranked_by": metric, "top": best,
        "errors": [r for r in rows if "error" in r][:3],
        "note": "Prefer params whose TEST metrics hold up and whose neighbours also score well (robustness > peak).",
    }
