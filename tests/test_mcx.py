import os
import unittest
from unittest.mock import patch

import pandas as pd

from angelone_mcp import history, instruments, market
from angelone_mcp.http_server import public_candles
from angelone_mcp.open_interest import get_live_oi


class MiniTests(unittest.TestCase):
    names = {"Gold Mini": "GOLDM", "Silver Mini": "SILVERM",
             "Crude Mini": "CRUDEOILM", "Natural Gas Mini": "NATGASMINI"}

    def setUp(self):
        rows = []
        for root in self.names.values():
            for expiry, kind in [("2099-02-01", "FUTCOM"), ("2001-01-01", "FUTCOM"),
                                 ("2099-01-01", "OPTFUT"), ("2099-01-01", "FUTCOM")]:
                date = pd.Timestamp(expiry)
                symbol = root + date.strftime("%d%b%y").upper() + ("FUT" if kind == "FUTCOM" else "100CE")
                rows.append(dict(symbol=symbol, symbol_u=symbol, name=root, name_u=root,
                                 token=str(len(rows)), exch_seg="MCX", instrumenttype=kind,
                                 expiry_dt=date, expiry=date.strftime("%d%b%Y").upper(),
                                 lotsize=10, tick_size=1, strike=None))
        self.enterContext(patch.object(instruments, "load", return_value=pd.DataFrame(rows)))
        self.data = self.enterContext(patch.object(market.session, "data"))
        self.enterContext(patch.dict(os.environ, dict.fromkeys(
            ["ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"], "test")))

    def test_lookup(self):
        for alias, root in self.names.items():
            with self.subTest(alias=alias):
                front = instruments.resolve_data(alias, "NSE")
                self.assertEqual(front["symbol"], root + "01JAN99FUT")
                self.assertEqual(instruments.resolve_data(root, "MCX"), front)
                self.assertEqual(instruments.expiries(alias, "FUT"), ["01JAN2099", "01FEB2099"])
                self.assertEqual([r["expiry"] for r in instruments.search(alias)], ["01JAN2099", "01FEB2099"])
                other = root + "01FEB99FUT"
                self.assertEqual(instruments.resolve_data(other, "MCX")["symbol"], other)

    def test_quotes_and_oi(self):
        self.data.return_value = {"fetched": [{"symbolToken": "0", "opnInterest": 12}]}
        market.quotes(["NIFTY", "MCX:Gold Mini", "SILVERM", "Crude Oil Mini", "NATGASMINI"])
        self.data.assert_called_once_with("getMarketData", "FULL",
                                          {"NSE": ["99926000"], "MCX": ["3", "7", "11", "15"]})
        result = get_live_oi("Gold Mini", "futures", "01FEB2099")
        self.assertEqual(result["contracts"][0]["oi"], 12)
        self.data.assert_called_with("getMarketData", "FULL", {"MCX": ["0"]})

    @patch("angelone_mcp.http_server._next_history", 0)
    def test_date_bounds(self):
        self.data.return_value = [["2025-01-02T22:00:00+05:30", 10, 11, 9, 10, 2]]
        dates = dict(interval="5m", from_date="2025-01-02", to_date="2025-01-02")
        for fetch in (public_candles, market.candles):
            fetch("Gold Mini", **dates)
            params = self.data.call_args.args[1]
            self.assertEqual(params["exchange"], "MCX")
            self.assertEqual(params["symboltoken"], "3")
            self.assertEqual(params["fromdate"], "2025-01-02 09:00")
            self.assertEqual(params["todate"], "2025-01-02 23:55")

    def test_custom_history(self):
        self.data.return_value = [[f"2025-01-02T09:{minute}:00+05:30", 10, 11, 9, 10, 2]
                                  for minute in ("00", "15", "44", "45")]
        job = history.start_history("Silver Mini", interval="45m", from_date="2025-01-02", to_date="2025-01-02")
        self.assertTrue(history._busy.acquire(timeout=10))
        history._busy.release()
        result = history.read_history(job["history_id"], limit=10)
        self.assertEqual(result["contract"], "SILVERM01JAN99FUT")
        self.assertEqual([row[-1] for row in result["candles"]], [6, 2])
