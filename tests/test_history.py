import os
import unittest
from unittest.mock import patch

import pandas as pd
from angelone_mcp import history
from angelone_mcp.client import AngelError


class HistoryTests(unittest.TestCase):
    def download(self, **kwargs):
        env = dict.fromkeys(["ANGEL_API_KEY","ANGEL_CLIENT_CODE","ANGEL_PIN","ANGEL_TOTP_SECRET"], "test")
        with patch.dict(os.environ, env), patch("angelone_mcp.history.time.sleep"):
            key = history.start_history("NIFTY", **kwargs)["history_id"]
            self.assertTrue(history._busy.acquire(timeout=10))
            history._busy.release()
            return key

    def test_paging_and_backtest(self):
        def data(method, params):
            self.assertEqual(method, "getCandleData")
            dates = pd.date_range(params["fromdate"][:10], params["todate"][:10])
            return [[str(t)[:10]+"T09:15:00+05:30",100,103,98,101,100] for t in dates]
        with patch("angelone_mcp.market.session.data", side_effect=data) as broker:
            key = self.download(interval="1m", from_date="2024-01-01", to_date="2024-03-02")
            self.assertEqual(broker.call_count, 3)
            result = history.read_history(key, limit=10)
            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["bars"], 62)
            self.assertEqual(result["next_offset"], 10)
            self.assertEqual(history.read_history(key, 10, 100)["candles"][0][0], "2024-01-11 09:15:00")
            result = history.backtest_strategy(key, "close > ema_5 or close > open", "close > 0", ["ema_5"])
            self.assertEqual(result["bars"], 62)
            self.assertGreater(result["trades"], 0)
            self.assertEqual(broker.call_count, 3)

    def test_auto_stop_and_failure(self):
        with patch("angelone_mcp.market.candles", side_effect=AngelError("No candles")):
            result = history.read_history(self.download())
            self.assertEqual(result["empty_windows"], 3)
            self.assertEqual(result["status"], "empty")
        with patch("angelone_mcp.market.candles", side_effect=AngelError("sensitive")):
            result = history.read_history(self.download())
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("sensitive", str(result))
        with self.assertRaises(ValueError):
            history.read_history("../test")

    def test_custom_intervals(self):
        source = pd.DataFrame(dict(open=[1,2,3], high=[2,3,4], low=[0,1,2], close=[2,3,4], volume=[1,2,3]),
                              index=pd.date_range("2024-01-02 09:15", periods=3, freq="min", name="ts"))
        with patch("angelone_mcp.market.candles", return_value=source):
            for iv, expected in [("2m",2),("1w",1),("1mo",1)]:
                key = self.download(interval=iv, from_date="2024-01-02", to_date="2024-01-02")
                page = history.read_history(key, limit=10)
                self.assertEqual(len(page["candles"]), expected)
                self.assertEqual(sum(row[-1] for row in page["candles"]), 6)
