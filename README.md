# Angel One SmartAPI MCP server

An MCP server (Python, `mcp` SDK v2) that connects Claude or any MCP client to Angel One SmartAPI.
You can use it to study Indian markets, research strategies, backtest them and, if you turn trading on, place orders.

## MCX mini futures

| Name | Symbol |
| --- | --- |
| Gold Mini | GOLDM |
| Silver Mini | SILVERM |
| Crude Oil Mini | CRUDEOILM |
| Natural Gas Mini | NATGASMINI |

Use either column with get_candles or start_history. The server selects the nearest
unexpired MCX future by IST date. Each download covers one contract and does
not combine expiries. To select another month, use search_instruments with
exchange MCX and instrument_type FUTCOM, then pass the full returned symbol
and exchange MCX. History depends on the contract and broker availability.

- Try get_candles(symbol="Gold Mini", interval="5m", days=3).
- Try list_expiries(underlying="SILVERM", kind="FUT").
- Try get_live_oi(underlying="CRUDEOILM", kind="futures").
- Private get_quotes accepts mixed symbols such as ["NIFTY", "MCX:NATGASMINI"].

Date-only requests include the evening session. Custom intraday bars start
at 09:00 IST on MCX. The shortcuts apply to data queries only.

## Deploy the MCP server on Render

1. Use the contents of `angelone-mcp` as the root of a private Git repository. Keep
   `render.yaml`, `uv.lock` and `pyproject.toml` at the top level. Exclude `.env`, virtual
   environments, logs and `data/`. The separate scripts in `algo/` do not run on Render.
2. In Render select **New > Blueprint** and connect the repository. For a manual web
   service, use the build and start commands in `render.yaml`. Public mode requires
   no account credentials or MCP token.
3. Check `https://<your-service>.onrender.com/healthz`, then connect a Streamable HTTP
   client to `https://<your-service>.onrender.com/mcp` with authentication set to None.
   Public tools are `search_instruments`, `list_expiries`, `estimate_costs`, `get_live_oi` and `get_candles`,
   plus `start_history`, `read_history` and `backtest_strategy` for longer research.
   Public history uses the server's Angel One account. Set the four Angel One credentials
   in Render to enable it. Anyone can then request historical data against that account's
   quota. Leave credentials unset to disable broker access. Anonymous `get_candles` previews allow
   up to 500 bars, 365 days daily or 30 days intraday, one request per 3 seconds per
   process. CSV exports and standalone indicator snapshots require private access.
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

## Open interest

`get_live_oi` uses the server's Angel One credentials and shared quote quota. Each
call fetches a snapshot. Check each contract's exchange feed time for freshness,
especially outside market hours. The retrieval time alone cannot establish freshness.

- Try “Use get_live_oi for NIFTY options with five strikes on each side of ATM.
  Show CE and PE open interest, volume, last traded price and exchange feed time.”
- Try “Use get_live_oi for RELIANCE with kind futures and the nearest expiry.”

Omit expiry for the nearest contract or use YYYY-MM-DD. Options allow 0–12 strikes
on either side. Totals and PCR apply only to displayed strikes. Missing OI makes
totals and PCR unavailable. Zero call OI also leaves PCR undefined.
See the [Angel One FULL quote fields](https://smartapi.angelone.in/docs/Edis/).

## Long history and ChatGPT backtesting

In ChatGPT web, add a custom MCP server from Plugins using
`https://<your-service>.onrender.com/mcp` and no authentication, or refresh your
existing connection. See [OpenAI setup](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).
Never send broker secrets in chat. Set the four broker variables on Render.
All anonymous users share the same server credentials, quota and temporary storage.
Only use this public setup if you intend to share data access. Account and order tools
remain separate. Keep live trading disabled.

Try this prompt in ChatGPT with the plugin enabled.

> Use start_history for NIFTY on NSE, interval 5m, from 2025-01-01 to 2025-12-31.
> Poll read_history with the returned history_id every 10 seconds until ready.
> Report coverage and empty windows. Run backtest_strategy on that ID with ema_9
> and ema_21, long on a bullish crossover and exit on a bearish crossover.
> Use intraday mode and INTRADAY costs. Report trades, drawdown, costs assumed and
> net return. Treat the index as a simulation and do not place orders.

- For maximum history omit from_date. The service searches backwards from to_date
  (default today) to 1990 or three consecutive empty windows. This heuristic can
  miss earlier data after gaps. Use explicit dates to check a specific period.
  A failed download is never marked ready. Verify first, last, bars and empty_windows.
- Native intervals are 1m, 3m, 5m, 10m, 15m, 30m, 1h and 1d. Windows follow
  [Angel One historical API limits](https://smartapi.angelone.in/docs/ResponseStructure).
  Weekly (1w) and monthly (1mo) bars use daily data. Custom minute intervals
  through 720 minutes use 1m data aligned at 09:15 IST for NSE/BSE/NFO/BFO.
  Aggregated timestamps are the first observed bar. Edge periods may be partial.
- Use read_history with limit 1-500 and next_offset as the next offset to view
  raw data. A limit of zero returns coverage only. The separate get_candles
  tool is for short previews.
- Use backtest_strategy with the ID directly. The limit is 150,000 bars per run.
  For larger datasets select date subsets. Each run resets capital, positions and
  indicator warm-up, so separate runs do not equal one continuous simulation.
  Use at most six indicators with integer periods. Costs are estimates.
- Run one service process. It handles one long download or backtest at once and
  retains only the three newest downloads. Anyone can start a download and evict
  an older one. IDs are temporary and stop working on restart or redeploy.
