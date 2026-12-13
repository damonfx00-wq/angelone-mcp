import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from angelone_mcp import client, market


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.session = client.AngelSession()
        self.enterContext(patch.dict(os.environ, ANGEL_API_KEY="test", ANGEL_PIN="0000",
                                     ANGEL_CLIENT_CODE="dummy", ANGEL_TOTP_SECRET="JBSWY3DPEHPK3PXP" * 2))
        self.enterContext(patch("requests.get", return_value=SimpleNamespace(text="127.0.0.1")))
        self.enterContext(patch("angelone_mcp.market.session", self.session))

    @staticmethod
    def response(data, status=True, code=""):
        return SimpleNamespace(content=json.dumps(dict(status=status, data=data, errorcode=code,
                                                       message="private message")).encode())

    @patch("requests.request")
    def test_sdk_candles(self, request):
        request.side_effect = [
            self.response(dict(jwtToken="test", refreshToken="test", feedToken="test")),
            self.response(dict(clientcode="dummy")),
            self.response([["2025-01-02T09:15:00+05:30",1,2,1,2,0]])]
        df = market.candles("Nifty 50", "NSE", "1d", "2025-01-01", "2025-01-10", cache=False)
        self.assertEqual(df.iloc[0]["close"], 2)
        self.assertEqual(json.loads(request.call_args.kwargs["data"])["symboltoken"], "99926000")

    @patch("requests.request")
    def test_rejected_login(self, request):
        request.return_value = self.response(None, False, "AB1234")
        for _ in range(2):
            with self.assertRaises(client.BrokerFailure) as caught:
                self.session.data("getCandleData", {})
            msg = client.history_error(caught.exception)
            self.assertIn("AB1234", msg)
            self.assertNotIn("private", msg)
        request.assert_called_once()

    @patch("requests.request")
    def test_bad_totp(self, request):
        with patch.dict(os.environ, ANGEL_TOTP_SECRET="123456"):
            with self.assertRaisesRegex(client.BrokerFailure, "TOTP"):
                self.session.data("getCandleData", {})
        request.assert_not_called()
