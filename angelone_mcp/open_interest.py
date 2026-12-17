"""Read-only Angel One open interest snapshots."""
import math
import threading
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from . import instruments, market
from .client import AngelError, BrokerFailure

_lock = threading.Lock()


class _DirectoryError(ValueError):
    pass


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number) if number.is_integer() else number


def get_live_oi(underlying: str, kind: Literal["options", "futures"] = "options",
                expiry: str | None = None, strikes_around_atm: int = 5) -> dict:
    """Get an Angel One open interest snapshot for an index or stock like NIFTY or RELIANCE.
    For MCX GOLDM, SILVERM, CRUDEOILM or NATGASMINI use futures. Expiry defaults to nearest, otherwise DDMONYYYY or YYYY-MM-DD.
    For options select 0-12 strikes on each side of ATM. PCR covers displayed strikes only.
    Check exchange feed times before calling this live. Closed markets can return old quotes."""
    name = instruments.mini_root(underlying) or underlying.strip().upper()
    if name in {"NIFTY50", "NIFTY 50"}:
        name = "NIFTY"
    if not name or len(name) > 50 or ":" in name or len(expiry or "") > 16 or not 0 <= strikes_around_atm <= 12:
        raise ValueError("Use a single underlying, a valid expiry and 0-12 strikes per side.")
    if not _lock.acquire(blocking=False):
        raise ValueError("An OI request is running. Retry shortly.")
    try:
        try:
            rows, exp = instruments.derivative_contracts(name, expiry, futures=kind == "futures")
        except AngelError:
            raise _DirectoryError("No matching contracts. Check the underlying and list_expiries.") from None
        except Exception:
            raise _DirectoryError("Instrument directory unavailable. Retry later.") from None

        segment = str(rows["exch_seg"].iloc[0])
        result = dict(underlying=name, kind=kind, expiry=exp, exchange=segment,
                      lot_size=int(rows["lotsize"].iloc[0]))
        if kind == "options":
            spot_quotes = market.quotes([name], "BSE" if segment == "BFO" else "NSE", "LTP")
            spot = _number(spot_quotes[0].get("ltp")) if spot_quotes else None
            rows = rows[rows["symbol_u"].str.endswith(("CE", "PE"))].dropna(subset=["strike"])
            strikes = sorted(set(map(float, rows["strike"])))
            if not spot or not strikes:
                raise LookupError("Missing spot or strikes")
            i = min(range(len(strikes)), key=lambda j: abs(strikes[j] - spot))
            selected = strikes[max(0, i - strikes_around_atm):i + strikes_around_atm + 1]
            rows = rows[rows["strike"].isin(selected)]
            result.update(spot=spot, atm=strikes[i])
        if not 1 <= len(rows) <= 50:
            raise LookupError("Unexpected contract count")
        quotes = market.ltp_map({segment: rows["token"].astype(str).tolist()})
        contracts = []
        for row in rows.itertuples():
            q = quotes.get(str(row.token), {})
            contract = dict(symbol=row.symbol, oi=_number(q.get("opnInterest")),
                            ltp=_number(q.get("ltp")), volume=_number(q.get("tradeVolume")),
                            exchange_feed_time=q.get("exchFeedTime"))
            if kind == "options":
                contract.update(strike=float(row.strike), side=row.symbol_u[-2:])
            contracts.append(contract)
        if all(c["oi"] is None for c in contracts):
            raise LookupError("Missing OI")
        complete = all(c["oi"] is not None for c in contracts)
        if kind == "options":
            contracts.sort(key=lambda c: (c["strike"], c["side"]))
            pairs = {(c["strike"], c["side"]) for c in contracts}
            complete = complete and len(pairs) == len(contracts) == len(selected) * 2
            calls = sum(c["oi"] for c in contracts if c["side"] == "CE") if complete else None
            puts = sum(c["oi"] for c in contracts if c["side"] == "PE") if complete else None
            result.update(displayed_call_oi=calls, displayed_put_oi=puts,
                          displayed_pcr=round(puts / calls, 4) if calls else None)
        result.update(contracts=contracts, complete_oi=complete,
                      fetched_at_ist=datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds"))
        return result
    except BrokerFailure as exc:
        raise ValueError(str(exc)) from None
    except _DirectoryError:
        raise
    except Exception:
        raise ValueError("OI or spot unavailable. Check broker access and contract availability.") from None
    finally:
        _lock.release()
