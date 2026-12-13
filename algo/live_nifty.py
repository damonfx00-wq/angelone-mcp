"""
Live NIFTY price + intraday chart in the terminal (Angel One SmartAPI).

    cd /d D:\\script\\mcp\\angelone-mcp
    uv run python algo\\live_nifty.py                 # NIFTY, 1s refresh
    uv run python algo\\live_nifty.py --symbol BANKNIFTY --refresh 2

Seeds the chart with today's 1-minute candles, then polls the live quote and keeps
building the current minute's bar. Ctrl+C to quit.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rich.console import Console, Group  # noqa: E402
from rich.live import Live  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402
from rich.text import Text  # noqa: E402

import pandas as pd  # noqa: E402

from angelone_mcp import market  # noqa: E402
from angelone_mcp.indicators import adx as adx_fn  # noqa: E402
from angelone_mcp.client import AngelError  # noqa: E402

console = Console()


def load_sessions(symbol: str) -> tuple[dict, dict]:
    """(previous session, latest session) as minute -> [open, high, low, close]."""
    try:
        df = market.candles(symbol, "NSE", "ONE_MINUTE", days=6)
    except AngelError:
        return {}, {}
    days = sorted(set(df.index.date))

    def to_dict(d):
        part = df[df.index.date == d]
        return {ts.to_pydatetime(): [r.open, r.high, r.low, r.close] for ts, r in part.iterrows()}
    return (to_dict(days[-2]) if len(days) > 1 else {}), to_dict(days[-1])


def last_session_bars(symbol: str) -> dict[datetime, list[float]]:
    return load_sessions(symbol)[1]


def render_chart(bars: dict[datetime, list[float]], width: int, height: int, prev_close: float | None) -> Text:
    """Candle chart: one column per minute (latest `width` minutes)."""
    keys = sorted(bars)[-width:]
    if not keys:
        return Text("waiting for data...")
    data = [bars[k] for k in keys]
    lo = min(b[2] for b in data)
    hi = max(b[1] for b in data)
    if prev_close and lo * 0.997 < prev_close < hi * 1.003:
        lo, hi = min(lo, prev_close), max(hi, prev_close)
    span = (hi - lo) or 1.0

    def row_of(p: float) -> int:  # 0 = top row
        return int(round((hi - p) / span * (height - 1)))

    grid = [[(" ", "")] * len(data) for _ in range(height)]
    pc_row = row_of(prev_close) if prev_close and lo <= prev_close <= hi else None
    if pc_row is not None:
        for c in range(len(data)):
            grid[pc_row][c] = ("┄", "grey35")
    for c, (o, h, l, cl) in enumerate(data):
        colour = "green" if cl >= o else "red"
        top, bot = row_of(h), row_of(l)
        btop, bbot = sorted((row_of(o), row_of(cl)))
        for r in range(top, bot + 1):
            grid[r][c] = ("█" if btop <= r <= bbot else "│", colour)
    grid[row_of(data[-1][3])][-1] = ("●", "bold yellow")

    label_w = 10
    out = Text()
    for r in range(height):
        price = hi - r * span / (height - 1)
        label = f"{price:>9.2f} " if r % 3 == 0 or r == height - 1 else " " * label_w
        out.append(label, style="grey62")
        for ch, st in grid[r]:
            out.append(ch, style=st)
        out.append("\n")
    # time axis
    axis = [" "] * len(keys)
    step = max(15, len(keys) // 6)
    for i in range(0, len(keys), step):
        s = keys[i].strftime("%H:%M")
        if i + len(s) <= len(axis):
            axis[i:i + len(s)] = list(s)
    out.append(" " * label_w + "".join(axis), style="grey62")
    return out


_BRAILLE = [[0x01, 0x08], [0x02, 0x10], [0x04, 0x20], [0x40, 0x80]]  # [row][col] dot bits


def render_line(bars: dict[datetime, list[float]], width: int, height: int, prev_close: float | None) -> Text:
    """Smooth braille line chart of closes: each character cell = 2 minutes x 4 sub-rows."""
    keys = sorted(bars)[-(width * 2):]
    if not keys:
        return Text("waiting for data...")
    closes = [bars[k][3] for k in keys]
    lo, hi = min(closes), max(closes)
    if prev_close and lo * 0.997 < prev_close < hi * 1.003:
        lo, hi = min(lo, prev_close), max(hi, prev_close)
    pad = (hi - lo) * 0.05 or 1.0
    lo, hi = lo - pad, hi + pad
    span = hi - lo
    dots_h = height * 4

    def y_of(p: float) -> int:  # 0 = top dot row
        return min(dots_h - 1, max(0, int(round((hi - p) / span * (dots_h - 1)))))

    ncols = (len(closes) + 1) // 2
    cells = [[0] * ncols for _ in range(height)]
    prev_y = None
    for x, p in enumerate(closes):
        y = y_of(p)
        ys = range(min(y, prev_y), max(y, prev_y) + 1) if prev_y is not None else [y]
        for yy in ys:  # fill vertically so the line is continuous
            cells[yy // 4][x // 2] |= _BRAILLE[yy % 4][x % 2]
        prev_y = y

    up = prev_close is None or closes[-1] >= prev_close
    colour = "green" if up else "red"
    pc_row = (y_of(prev_close) // 4) if prev_close and lo <= prev_close <= hi else None
    last_row = y_of(closes[-1]) // 4

    label_w = 10
    out = Text()
    for r in range(height):
        price = hi - (r * 4 + 1.5) / (dots_h - 1) * span
        if r == last_row:
            out.append(f"{closes[-1]:>9.2f} ", style=f"bold {colour}")
        elif r % 3 == 0:
            out.append(f"{price:>9.2f} ", style="grey62")
        else:
            out.append(" " * label_w)
        for c in range(ncols):
            bits = cells[r][c]
            if bits:
                out.append(chr(0x2800 + bits), style=colour)
            elif r == pc_row:
                out.append("┄", style="grey35")
            else:
                out.append(" ")
        out.append("\n")
    axis = [" "] * ncols
    step = max(8, ncols // 6)
    for i in range(0, ncols, step):
        s = keys[i * 2].strftime("%H:%M")
        if i + len(s) <= ncols:
            axis[i:i + len(s)] = list(s)
    out.append(" " * label_w + "".join(axis), style="grey62")
    return out


def plot_lines(keys: list[datetime], series: list[tuple[list[float], str]], height: int,
               ref: float | None = None, label: tuple[float, str] | None = None,
               fmt: str = "{:>9.2f} ", axis: bool = True, fit_ref: bool = True) -> Text:
    """Solid box-drawing line chart. The first series is drawn last so it stays on top.
    ref = dotted horizontal reference line; label = (value, style) shown bold on the y axis."""
    vals = [v for vs, _ in series for v in vs if v == v]  # drop NaN
    if not vals:
        return Text("waiting for data...")
    lo, hi = min(vals), max(vals)
    if ref is not None and (fit_ref or lo * 0.997 < ref < hi * 1.003):
        lo, hi = min(lo, ref), max(hi, ref)
    span = (hi - lo) or 1.0
    n = len(keys)

    def row_of(p: float) -> int:  # 0 = top row
        return int(round((hi - p) / span * (height - 1)))

    grid = [[(" ", "")] * n for _ in range(height)]
    ref_row = row_of(ref) if ref is not None and lo <= ref <= hi else None
    if ref_row is not None:
        grid[ref_row] = [("┄", "grey35")] * n

    for vs, colour in reversed(series):
        prev = None
        for x, v in enumerate(vs):
            if v != v:  # NaN (indicator warming up)
                prev = None
                continue
            y1 = row_of(v)
            if prev is None:
                grid[y1][x] = ("─", colour)
            else:
                y0 = prev
                if y0 == y1:
                    grid[y0][x] = ("─", colour)
                elif y1 < y0:   # up
                    grid[y0][x], grid[y1][x] = ("╯", colour), ("╭", colour)
                else:           # down
                    grid[y0][x], grid[y1][x] = ("╮", colour), ("╰", colour)
                for r in range(min(y0, y1) + 1, max(y0, y1)):
                    grid[r][x] = ("│", colour)
            prev = y1

    label_w = len(fmt.format(0.0))
    label_row = row_of(label[0]) if label else None
    out = Text()
    for r in range(height):
        if r == label_row:
            out.append(fmt.format(label[0]), style=f"bold {label[1]}")
        elif r % 3 == 0 or r == height - 1:
            out.append(fmt.format(hi - r * span / (height - 1)), style="grey62")
        else:
            out.append(" " * label_w)
        for ch, st in grid[r]:
            out.append(ch, style=st)
        if r < height - 1 or axis:
            out.append("\n")
    if axis:
        ax = [" "] * n
        step = max(15, n // 6)
        for i in range(0, n, step):
            t = keys[i].strftime("%H:%M")
            if i + len(t) <= n:
                ax[i:i + len(t)] = list(t)
        out.append(" " * label_w + "".join(ax), style="grey62")
    return out


def indicators(warm: dict, bars: dict) -> pd.DataFrame:
    """EMA 5 / EMA 9 on HLC/3 and ADX(14) on 1-min bars, warmed up with the previous session."""
    allb = {**warm, **bars}
    df = pd.DataFrame.from_dict(allb, orient="index", columns=["open", "high", "low", "close"]).sort_index()
    hlc3 = (df["high"] + df["low"] + df["close"]) / 3
    df["ema5"] = hlc3.ewm(span=5, adjust=False).mean()
    df["ema9"] = hlc3.ewm(span=9, adjust=False).mean()
    df = df.join(adx_fn(df, 14))
    return df.loc[df.index.isin(list(bars))]


def render_solid(bars, width: int, height: int, prev_close: float | None, ind: pd.DataFrame | None = None) -> Text:
    keys = sorted(bars)[-width:]
    if not keys:
        return Text("waiting for data...")
    closes = [bars[k][3] for k in keys]
    colour = "green" if prev_close is None or closes[-1] >= prev_close else "red"
    series = [(closes, colour)]
    if ind is not None and len(ind):
        sub = ind.reindex(keys)
        series += [(sub["ema5"].tolist(), "yellow"), (sub["ema9"].tolist(), "magenta")]
    return plot_lines(keys, series, height, ref=prev_close, label=(closes[-1], colour), fit_ref=False)


def render_adx(bars, width: int, height: int, ind: pd.DataFrame) -> Text:
    keys = sorted(bars)[-width:]
    sub = ind.reindex(keys)
    series = [(sub["adx"].tolist(), "bright_white"), (sub["pdi"].tolist(), "green"), (sub["ndi"].tolist(), "red")]
    last = sub["adx"].dropna()
    lab = (float(last.iloc[-1]), "bright_white") if len(last) else None
    return plot_lines(keys, series, height, ref=25.0, label=lab, fmt="{:>9.1f} ", axis=False)


def ind_row(ind) -> Text:
    if ind is None or not len(ind):
        return Text("")
    r = ind.iloc[-1]
    t = Text()
    t.append("EMA5 ", style="yellow"); t.append(f"{r.ema5:,.2f}   ")
    t.append("EMA9 ", style="magenta"); t.append(f"{r.ema9:,.2f}   ")
    bull = r.ema5 >= r.ema9
    t.append("EMA5>9 bullish" if bull else "EMA5<9 bearish", style="green" if bull else "red")
    t.append("      ADX(14) ", style="bright_white"); t.append(f"{r.adx:.1f}", style="bold")
    t.append(" trending" if r.adx >= 25 else " weak", style="cyan" if r.adx >= 25 else "grey62")
    t.append("   +DI ", style="green"); t.append(f"{r.pdi:.1f}")
    t.append("   -DI ", style="red"); t.append(f"{r.ndi:.1f}")
    t.append("    (HLC/3 source, 1-min)", style="grey50")
    return t


def header(q: dict, symbol: str, stale: bool) -> Table:
    ltp, chg, pct = q.get("ltp", 0), q.get("netChange", 0), q.get("percentChange", 0)
    colour = "green" if chg >= 0 else "red"
    arrow = "▲" if chg >= 0 else "▼"
    t = Table.grid(expand=True, padding=(0, 2))
    for _ in range(6):
        t.add_column()
    t.add_row(
        Text(symbol, style="bold cyan"),
        Text(f"{ltp:,.2f}", style=f"bold {colour}"),
        Text(f"{arrow} {chg:+,.2f} ({pct:+.2f}%)", style=colour),
        Text(f"O {q.get('open', 0):,.2f}  H {q.get('high', 0):,.2f}"),
        Text(f"L {q.get('low', 0):,.2f}  PC {q.get('close', 0):,.2f}"),
        Text(f"{q.get('exchFeedTime', '')}" + ("  (stale)" if stale else ""), style="grey62"),
    )
    return t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--refresh", type=float, default=1.0, help="seconds between quotes")
    ap.add_argument("--style", choices=["line", "dots", "candle"], default="line")
    args = ap.parse_args()
    sym = args.symbol.upper()

    with console.status(f"Logging in and loading today's {sym} 1-min candles..."):
        warm, bars = load_sessions(sym)
    last_q: dict = {}
    last_ok = 0.0
    err = ""
    last_reseed = time.time()

    def frame():
        w, h = shutil.get_terminal_size((120, 35))
        cw = max(20, w - 16)
        try:
            ind = indicators(warm, bars) if bars else None
        except Exception:
            ind = None
        adx_h = 6 if ind is not None and h >= 26 else 0
        ch = max(8, h - 11 - (adx_h + 1 if adx_h else 0))
        if args.style == "line":
            chart = render_solid(bars, cw, ch, last_q.get("close"), ind)
        else:
            draw = {"dots": render_line, "candle": render_chart}[args.style]
            chart = draw(bars, cw, ch, last_q.get("close"))
        stale = time.time() - last_ok > max(10, 5 * args.refresh)
        parts = [header(last_q, sym, stale) if last_q else Text("fetching quote..."), ind_row(ind), Text(""), chart]
        if adx_h:
            parts += [Text("ADX(14) ", style="bright_white") + Text("+DI ", style="green") + Text("-DI", style="red")
                      + Text("   \u2504 25 = trend threshold", style="grey50"), render_adx(bars, cw, adx_h, ind)]
        body = Group(*parts)
        foot = f"refresh {args.refresh:g}s · Ctrl+C to quit" + (f" · [red]{err}[/]" if err else "")
        return Panel(body, title=f"[bold]{sym} live · 1-min[/]", subtitle=foot, border_style="cyan")

    with Live(frame(), console=console, screen=True, auto_refresh=False) as live:
        try:
            while True:
                try:
                    q = market.quotes([sym], "NSE", "FULL")[0]
                    last_q, last_ok, err = q, time.time(), ""
                    ltp = float(q["ltp"])
                    now = datetime.now().replace(second=0, microsecond=0)
                    in_session = now.time() >= datetime.strptime("09:15", "%H:%M").time() and \
                        now.time() <= datetime.strptime("15:30", "%H:%M").time() and now.weekday() < 5
                    if in_session:
                        if bars and min(bars).date() != now.date():
                            warm.clear()  # new day: yesterday becomes indicator warm-up
                            warm.update(bars)
                            bars.clear()
                        b = bars.get(now)
                        if b is None:
                            bars[now] = [ltp, ltp, ltp, ltp]
                        else:
                            b[1], b[2], b[3] = max(b[1], ltp), min(b[2], ltp), ltp
                        # every 5 min, re-sync completed minutes with the exchange's candles
                        if time.time() - last_reseed > 300:
                            last_reseed = time.time()
                            fresh = last_session_bars(sym)
                            for k, v in fresh.items():
                                if k < now:
                                    bars[k] = v
                except Exception as e:  # keep the screen alive on transient API errors
                    err = str(e)[:80]
                live.update(frame(), refresh=True)
                time.sleep(args.refresh)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
