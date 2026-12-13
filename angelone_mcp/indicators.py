"""Technical indicators on OHLCV DataFrames (pure pandas/numpy, no TA-Lib).

Indicator spec strings (used by backtests/scans), e.g.:
  ema_20, sma_50, rsi_14, atr_14, natr_14, macd_12_26_9, bb_20_2, supertrend_10_3,
  adx_14, donchian_20, vwap, roc_10, stoch_14_3, obv, zscore_20, volsma_20, hhv_20, llv_20,
  pdhl (adds pdh, pdl, pdc = previous day high/low/close, day_open)
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def rma(s: pd.Series, n: int) -> pd.Series:  # Wilder smoothing
    return s.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up, dn = rma(d.clip(lower=0), n), rma(-d.clip(upper=0), n)
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift()
    return pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return rma(true_range(df), n)


def macd(close: pd.Series, f: int = 12, s: int = 26, sig: int = 9) -> pd.DataFrame:
    line = ema(close, f) - ema(close, s)
    signal = ema(line, sig)
    return pd.DataFrame({"macd": line, "signal": signal, "hist": line - signal})


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    m, sd = sma(close, n), close.rolling(n).std()
    return pd.DataFrame({"mid": m, "upper": m + k * sd, "lower": m - k * sd, "pctb": (close - (m - k * sd)) / (2 * k * sd)})


def supertrend(df: pd.DataFrame, n: int = 10, mult: float = 3.0) -> pd.DataFrame:
    a = atr(df, n).to_numpy()
    hl2 = ((df["high"] + df["low"]) / 2).to_numpy()
    close = df["close"].to_numpy()
    ub, lb = hl2 + mult * a, hl2 - mult * a
    fub, flb = ub.copy(), lb.copy()
    direction = np.ones(len(df))
    st = np.full(len(df), np.nan)
    for i in range(1, len(df)):
        if np.isnan(a[i]):
            continue
        fub[i] = ub[i] if (ub[i] < fub[i - 1] or close[i - 1] > fub[i - 1] or np.isnan(fub[i - 1])) else fub[i - 1]
        flb[i] = lb[i] if (lb[i] > flb[i - 1] or close[i - 1] < flb[i - 1] or np.isnan(flb[i - 1])) else flb[i - 1]
        if close[i] > fub[i - 1]:
            direction[i] = 1
        elif close[i] < flb[i - 1]:
            direction[i] = -1
        else:
            direction[i] = direction[i - 1]
        st[i] = flb[i] if direction[i] == 1 else fub[i]
    return pd.DataFrame({"st": st, "dir": direction}, index=df.index)


def adx(df: pd.DataFrame, n: int = 14) -> pd.DataFrame:
    up, dn = df["high"].diff(), -df["low"].diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    ndm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    tr = rma(true_range(df), n)
    pdi, ndi = 100 * rma(pdm, n) / tr, 100 * rma(ndm, n) / tr
    dx = 100 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan)
    return pd.DataFrame({"adx": rma(dx, n), "pdi": pdi, "ndi": ndi})


def vwap(df: pd.DataFrame) -> pd.Series:
    """Session VWAP, resetting each day (meaningful for intraday bars)."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    day = df.index.normalize()
    pv = (tp * df["volume"]).groupby(day).cumsum()
    vol = df["volume"].groupby(day).cumsum().replace(0, np.nan)
    return pv / vol


def stoch(df: pd.DataFrame, n: int = 14, d: int = 3) -> pd.DataFrame:
    ll, hh = df["low"].rolling(n).min(), df["high"].rolling(n).max()
    k = 100 * (df["close"] - ll) / (hh - ll).replace(0, np.nan)
    return pd.DataFrame({"k": k, "d": k.rolling(d).mean()})


def obv(df: pd.DataFrame) -> pd.Series:
    return (np.sign(df["close"].diff()).fillna(0) * df["volume"]).cumsum()


def add_indicators(df: pd.DataFrame, specs: list[str]) -> pd.DataFrame:
    """Add indicator columns named after each spec. Multi-output indicators add suffixed columns."""
    df = df.copy()
    c = df["close"]
    for spec in specs:
        spec = spec.strip().lower()
        if not spec or spec in df.columns:
            continue
        name, *p = spec.split("_")
        nums = [float(x) for x in p]
        i = [int(x) for x in nums]
        if name == "ema":
            df[spec] = ema(c, i[0])
        elif name == "sma":
            df[spec] = sma(c, i[0])
        elif name == "rsi":
            df[spec] = rsi(c, i[0] if i else 14)
        elif name == "atr":
            df[spec] = atr(df, i[0] if i else 14)
        elif name == "natr":
            df[spec] = 100 * atr(df, i[0] if i else 14) / c
        elif name == "macd":
            m = macd(c, *(i or [12, 26, 9]))
            df[spec], df[f"{spec}_signal"], df[f"{spec}_hist"] = m["macd"], m["signal"], m["hist"]
        elif name == "bb":
            b = bollinger(c, i[0] if i else 20, nums[1] if len(nums) > 1 else 2.0)
            for col in b:
                df[f"{spec}_{col}"] = b[col]
        elif name == "supertrend":
            s = supertrend(df, i[0] if i else 10, nums[1] if len(nums) > 1 else 3.0)
            df[spec], df[f"{spec}_dir"] = s["st"], s["dir"]
        elif name == "adx":
            a = adx(df, i[0] if i else 14)
            df[spec], df[f"{spec}_pdi"], df[f"{spec}_ndi"] = a["adx"], a["pdi"], a["ndi"]
        elif name == "donchian":
            n = i[0] if i else 20
            # Channel of the *previous* n bars so "close > donchian_20_upper" is a true breakout.
            df[f"{spec}_upper"] = df["high"].rolling(n).max().shift()
            df[f"{spec}_lower"] = df["low"].rolling(n).min().shift()
        elif name == "hhv":
            df[spec] = df["high"].rolling(i[0]).max()
        elif name == "llv":
            df[spec] = df["low"].rolling(i[0]).min()
        elif name == "vwap":
            df[spec] = vwap(df)
        elif name == "roc":
            df[spec] = 100 * c.pct_change(i[0] if i else 10)
        elif name == "stoch":
            s = stoch(df, *(i or [14, 3]))
            df[spec], df[f"{spec}_d"] = s["k"], s["d"]
        elif name == "obv":
            df[spec] = obv(df)
        elif name == "zscore":
            n = i[0] if i else 20
            df[spec] = (c - sma(c, n)) / c.rolling(n).std()
        elif name == "pdhl":
            # Previous day's high / low / close (for intraday bars).
            day = df.index.normalize()
            g = df.groupby(day).agg(h=("high", "max"), l=("low", "min"), c=("close", "last"), o=("open", "first")).shift()
            df["pdh"], df["pdl"], df["pdc"] = day.map(g["h"]).values, day.map(g["l"]).values, day.map(g["c"]).values
            df["day_open"] = day.map(df.groupby(day)["open"].first()).values
        elif name == "volsma":
            df[spec] = sma(df["volume"], i[0] if i else 20)
        else:
            raise ValueError(f"Unknown indicator spec '{spec}'")
    return df


def with_prev(df: pd.DataFrame) -> pd.DataFrame:
    """Add <col>_prev (1-bar lag) for every column, plus calendar helpers, for rule expressions."""
    df = df.copy()
    base = list(df.columns)
    for col in base:
        df[f"{col}_prev"] = df[col].shift()
    idx = df.index
    df["hour"], df["minute"] = idx.hour, idx.minute
    df["tod"] = idx.hour * 100 + idx.minute  # e.g. 915, 1330
    df["dow"] = idx.dayofweek
    df["bar_of_day"] = df.groupby(idx.normalize()).cumcount()
    return df
