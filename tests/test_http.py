import os
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from angelone_mcp.http_server import create_app


class HttpTests(unittest.TestCase):
    def test_missing_token(self):
        with patch.dict(os.environ, MCP_AUTH_TOKEN=""):
            with self.assertRaises(RuntimeError):
                create_app()

    def test_render_transport(self):
        hostname = "example.onrender.com"
        token = "x" * 40
        with patch.dict(os.environ, RENDER_EXTERNAL_HOSTNAME=hostname, MCP_AUTH_TOKEN=token):
            app = create_app()
        with TestClient(app, base_url=f"https://{hostname}") as client:
            self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
            self.assertEqual(client.post("/mcp").status_code, 401)
            self.assertEqual(client.get("/mcp", headers={"Authorization": "Bearer wrong"}).status_code, 401)
            client.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
            self.assertEqual(client.post("/mcp", json={}, headers={"Origin": "https://invalid.example"}).status_code, 403)

            def rpc(method, params):
                response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["result"]

            info = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "1"}})
            self.assertEqual(info["serverInfo"]["name"], "angelone")
            self.assertIn("get_quotes", [t["name"] for t in rpc("tools/list", {})["tools"]])
            cost = rpc("tools/call", {"name": "estimate_costs", "arguments": {"price": 100, "quantity": 5}})
            self.assertFalse(cost.get("isError"), cost)
            self.assertIn("round_trip", cost["content"][0]["text"])

class RuleTests(unittest.TestCase):
    def test_column_rules(self):
        import pandas as pd
        from angelone_mcp.backtest import _eval

        df = pd.DataFrame({"close": [10, 15], "open": [12, 11]})
        self.assertEqual(_eval(df, "close > open and close > 12").tolist(), [False, True])
        with self.assertRaises(ValueError):
            _eval(df, "close.mean()")
