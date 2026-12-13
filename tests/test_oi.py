import unittest
from unittest.mock import patch

import pandas as pd

from angelone_mcp.open_interest import get_live_oi


class OITests(unittest.TestCase):
    def setUp(self):
        rows = []
        for token, suffix, strike in [("1", "100CE", 100), ("2", "100PE", 100),
                                      ("3", "110CE", 110), ("4", "110PE", 110), ("5", "FUT", None)]:
            rows.append(dict(token=token, symbol="NIFTY"+suffix, symbol_u="NIFTY"+suffix,
                             name_u="NIFTY", lotsize=50, exch_seg="NFO", strike=strike,
                             expiry_dt=pd.Timestamp("2099-01-01"),
                             instrumenttype="FUTIDX" if suffix == "FUT" else "OPTIDX"))
        self.enterContext(patch("angelone_mcp.instruments.load", return_value=pd.DataFrame(rows)))
        self.data = self.enterContext(patch("angelone_mcp.market.session.data"))

    def test_options(self):
        self.data.side_effect = [{"fetched": [{"ltp": 101}]}, {"fetched": [
            {"symbolToken": "1", "opnInterest": "200", "exchFeedTime": "sample", "tradeVolume": 40},
            {"symbolToken": "2", "opnInterest": 300}]}]
        result = get_live_oi("Nifty 50", expiry="01JAN2099", strikes_around_atm=0)
        self.assertEqual(self.data.call_args.args, ("getMarketData", "FULL", {"NFO": ["1", "2"]}))
        self.assertEqual(result["displayed_pcr"], 1.5)
        self.assertEqual(result["contracts"][0]["exchange_feed_time"], "sample")
        self.assertTrue(result["complete_oi"])

    def test_incomplete(self):
        self.data.side_effect = [{"fetched": [{"ltp": 105}]}, {"fetched": [{"symbolToken": "1", "opnInterest": 0}]}]
        result = get_live_oi("NIFTY")
        self.assertFalse(result["complete_oi"])
        self.assertIsNone(result["displayed_pcr"])
        self.assertIsNone(result["contracts"][1]["oi"])

    def test_futures(self):
        self.data.return_value = {"fetched": [{"symbolToken": "5", "opnInterest": 25}]}
        result = get_live_oi("NIFTY", "futures")
        self.data.assert_called_once_with("getMarketData", "FULL", {"NFO": ["5"]})
        self.assertEqual(result["contracts"][0]["oi"], 25)

    def test_errors(self):
        with self.assertRaises(ValueError):
            get_live_oi("NIFTY", strikes_around_atm=13)
        self.data.assert_not_called()
        self.data.side_effect = RuntimeError("confidential")
        with self.assertRaisesRegex(ValueError, "OI or spot unavailable"):
            get_live_oi("NIFTY")
