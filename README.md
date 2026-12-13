# Angel One SmartAPI MCP server

An MCP server (Python, `mcp` SDK v2) that connects Claude or any MCP client to Angel One SmartAPI.
You can use it to study Indian markets, research strategies, backtest them and, if you turn trading on, place orders.

## Deploy the MCP server on Render

1. Use the contents of `angelone-mcp` as the root of a private Git repository. Keep
   `render.yaml`, `uv.lock` and `pyproject.toml` at the top level. Exclude `.env`, virtual
   environments, logs and `data/`. The separate scripts in `algo/` do not run on Render.
2. In Render select **New ? Blueprint** and connect the repository. For a manual web
   service, use the build and start commands in `render.yaml`. Public mode requires
   no account credentials or MCP token.
3. Check `https://<your-service>.onrender.com/healthz`, then connect a Streamable HTTP
   client to `https://<your-service>.onrender.com/mcp` with authentication set to None.
   Public tools are `search_instruments`, `list_expiries`, `estimate_costs` and `get_candles`.
   Public history uses the server's Angel One account. Set the four Angel One credentials
   in Render to enable it. Anyone can then request historical data against that account's
   quota. Leave credentials unset to disable broker access. Anonymous requests allow
   up to 500 bars, 365 days daily or 30 days intraday, one request per 3 seconds per
   process. CSV exports and indicator calculations require private access.
4. For private tools set the four Angel One credentials listed below in Render and
   generate a random `MCP_AUTH_TOKEN` of at least 32 printable ASCII characters without
   spaces. Send `Authorization: Bearer <MCP_AUTH_TOKEN>` to the same endpoint.
   Without a valid configured token, private tools stay disabled. Invalid authorization
   headers return 401. Anyone with the token can access the same brokerage account.
   Keep it private and use `login_status` to check broker connectivity.

The Blueprint uses a free web service with trading disabled and Indian time.
Allow for cold starts and treat caches and CSV exports as temporary server files.
See [Render free service limits](https://render.com/docs/free). Confirm broker network
requirements before considering live trading. Rules accept column names, numeric
and boolean literals, arithmetic, comparisons and logical operators. Function calls
and attribute access are disabled.

For local HTTP testing, generate a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`,
save it as `MCP_AUTH_TOKEN` in `.env`, and run `uv run python -m angelone_mcp.http_server`.
The default local endpoint is `http://127.0.0.1:10000/mcp`. Run offline tests with
`uv run python -m unittest discover -s tests`.

## Local stdio setup

1. Create a SmartAPI app at https://smartapi.angelbroking.com/ and copy the **API key**.
2. Enable TOTP at https://smartapi.angelbroking.com/enable-totp and copy the **base32 secret** (the text behind the QR code).
3. `copy .env.example .env` and fill in `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN` (MPIN), and `ANGEL_TOTP_SECRET`.
4. `uv sync`

### Register with Claude Code

```powershell
claude mcp add angelone --scope user -- uv --directory D:\script\mcp\angelone-mcp run angelone-mcp
```

### Claude Desktop / other clients (`mcpServers` JSON)

```json
"angelone": {
  "command": "uv",
  "args": ["--directory", "D:\\script\\mcp\\angelone-mcp", "run", "angelone-mcp"]
}
```

## Tools

| Area | Tools |
|---|---|
| Account | `login_status`, `get_funds`, `get_holdings`, `get_positions`, `get_order_book`, `get_trade_book` |
| Instruments | `search_instruments`, `list_expiries` |
| Market data | `get_quotes`, `get_candles` (auto-chunked, optional indicators, CSV export), `indicator_snapshot` |
| Derivatives | `option_chain` (OI, PCR, max pain), `option_greeks`, `market_movers`, `oi_buildup`, `put_call_ratio` |
| Strategy research | `backtest_strategy`, `optimize_strategy` (train/test split), `scan_symbols`, `estimate_costs` |
| Orders (guarded) | `place_order`, `modify_order`, `cancel_order` |

### Rule language (backtest / optimize / scan)

Rules are pandas expressions. You can use these columns:

- `open high low close volume`
- every indicator spec you list: `ema_N sma_N rsi_N atr_N natr_N macd_F_S_G bb_N_K supertrend_N_M adx_N donchian_N vwap roc_N stoch_N_D obv zscore_N volsma_N hhv_N llv_N`
- the sub-columns that multi-output indicators add (`_signal`, `_hist`, `_upper`, `_lower`, `_mid`, `_pctb`, `_dir`, `_pdi`, `_ndi`, `_d`)
- `<col>_prev` for the value on the previous bar
- `tod` (time of day as HHMM, e.g. 930), `dow` (day of week), `bar_of_day`

Examples:

```text
EMA crossover:   ema_9 > ema_21 and ema_9_prev <= ema_21_prev
Supertrend flip: supertrend_10_3_dir > 0 and supertrend_10_3_dir_prev < 0
Opening range:   tod >= 930 and close > hhv_3 ...   (intraday=true, product=INTRADAY)
Pullback:        close > ema_200 and rsi_2 < 10
```

Signals are evaluated on the bar's close and filled at the next bar's open. Stops and targets are checked inside each bar using the high and low; if a bar touches both, the backtest assumes the stop hit first. Costs include brokerage, STT, exchange fees, SEBI fees, stamp duty and GST. They are approximate: check them against Angel One's current tariff (`COSTS` in `backtest.py`).

## Safety

- Orders are blocked unless `ANGEL_ENABLE_TRADING=true` is set.
- Even then, each order needs `confirm=true`. Without it the tool only returns a preview.
- `.env`, `data/` (scrip master cache, SmartAPI logs, CSVs) are git-ignored. Keep your TOTP secret private.
- A backtest is not a promise of future results. Paper-trade a strategy before you put money behind it.
