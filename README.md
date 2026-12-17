# Glass-Box Bot V7
**Delta Exchange × Techfest IIT Bombay  |  17–18 December 2026**

GlassBox checks a trader's saved rules on completed candles. Before an order, it checks the proposed size against margin, fees and risk limits. The trader sees what triggered a signal, which checks passed, how many lots qualified and what the exchange reported.

## Start on Windows

1. Close older servers after checking open positions. Back up the relevant workspace. Extract the complete ZIP into a new folder. Python 3.12 with the Windows launcher is recommended.
2. Run `start_windows.bat` in the GlassBox folder and open http://127.0.0.1:8013. For a temporary judge site, use `launch_judge_host.bat` with the official cloudflared executable and a separate strong password. Run one server at a time and keep the laptop awake.
3. Local Windows data is in `%LOCALAPPDATA%\GlassBoxPaperV3`. The judge launcher uses `%LOCALAPPDATA%\GlassBoxHosted`. Use the same Windows account and launcher as the prior release to reuse that database.
4. On Linux or macOS run `sh start_mac_linux.sh`. Use Python 3.12, one process and one worker with persistent storage. The launcher binds to localhost.
5. See [Windows setup](START_HERE_V7.txt) and [hosting instructions](DEPLOY_AND_SUBMIT.md). Keep .env, API keys, local databases and judge login details private.

## Trader workflow

1. **Create Strategy** saves the contract, interval, indicator inputs, entry and exit rules, plus an independent Risk Contract. Adjust Global Risk as needed. Backtesting replays completed candles.
2. **Paper Trading** uses public Delta India market data, a virtual principal and local fills. The paper journal stays separate. Options remain long-premium paper only.
3. **Delta Exchange Connection** accepts your own Delta India Demo key and secret. Use a trusted browser on localhost or your protected HTTPS deployment. A successful signed wallet read confirms read access. Trading permission is checked on submission. Use the running server's approved outbound IP if the key is restricted. Credentials stay in process memory and are scoped to the browser. A separate manual exchange preview still requires confirmation.
4. **Automated Delta Demo** supports a single active session on one linear, USD-settled futures contract. The tab reads USD wallet balance, available margin, leverage, position and open orders from Demo. Start flat with no working orders on that contract and use a dedicated account. Pick a saved USD-risk futures strategy, enter a margin allocation and whole lots, review the plan and type `START DELTA DEMO`. Confirm within two minutes.
5. **Monitor** the next completed candle, exchange position, decision log and recent fills. A signal can be absent or blocked. Check the actual order ID in Delta Demo. Stop and verify the position and remaining orders before closing the server.

## What the backend does

- The FastAPI worker checks approximately every 10 seconds plus network time. A session lasts up to 25 minutes within a refreshed 30-minute browser credential window. Entry checks start with the next completed candle. New entries stop during the last 20 seconds. Rules and global caps are frozen at authorization. Changed settings require a fresh review.
- The gate sizes against the smaller of available margin and allocation, with the existing risk, global margin, spread, volatility and anomaly checks. Delta's actual leverage must fit the cap. GlassBox leaves the leverage setting unchanged. Gross USD stop and target distances use approved lots. Partial fills, fees, slippage and price gaps can change the outcome. The allocation is a sizing limit, not a separate wallet.
- The exchange daily allowance reserves planned risk per API key and Indian calendar day across pending, acknowledged and unknown submissions from this database. It differs from realized P&L and cannot account for trades made elsewhere. Partial fills retain the full planned reservation. A confirmed zero-fill automatic order releases its reservation.
- The bot requests immediate-or-cancel limit entries with stop and take-profit fields. It stores a client ID before submission, prevents repeat entry attempts on the same account key, product and candle, and checks filled size against the exchange position. An order ID alone does not establish a fill. Review unknown outcomes directly in Delta Demo before acting again.
- Pause blocks new entries and continues monitoring verified positions. Strategy exits, anomaly alerts when enabled, stop or target checks, the time limit and operator stops can request reduce-only exits. Verify protective orders and all exits directly on Delta Demo. Orders can fail or fill partially. An outage, sleep, restart or forced shutdown can leave positions open. Restarting the app does not resume Demo authorization.
- The automatic worker only uses Delta India testnet. The judge launcher also locks manual real-funds access. The previous individually confirmed private exchange workflow stays separate. This is a single-team prototype with shared strategy and paper data. Use a dedicated testnet account and limit access to trusted reviewers.

## Models and evidence

Python runs the strategy and Risk Contract. The optional Isolation Forest flags unusual combinations of recent market features. The BTCUSD five-minute Elastic Net estimates the largest absolute price excursion over the next three candles. This advisory estimate cannot authorize an order. The fitted artifact and chronological data splits from V6.2 are included in `ml_artifacts/BTCUSD_5m`. The original 17,280 candles produced 17,229 usable rows. Validation R² was 0.3527, test R² was 0.3684 and test MAE was 0.2302 percentage points. These results measure excursion estimation, not trading profits.

Optional NVIDIA Nemotron explains selected decision evidence on request. To use it, copy `.env.example` to `.env`, set your own NVIDIA key and supported model, restart and check AI & Model Lab. A local explanation remains available. The LLM has no order authority.

## Demonstrating value for Delta

Use the same strategy with two requested sizes. Compare requested and approved lots, the risk checks, fees and confirmed fills. In a pilot, measure completed orders and returning traders. An illustrative 100 traders completing 10 additional orders each month at $200 notional would add $200,000 monthly notional. Multiply actual eligible volume by the effective fee rate to estimate gross fees. Paper and testnet fills produce no production trading revenue. The example is a hypothesis to test.

## Reproduce the tests

Install `python -m pip install -r requirements-dev.txt` and run `python -m pytest -q` in the project folder. Tests use offline account responses. No API keys are supplied. Review the verification note before presenting. [Delta India API documentation](https://docs.delta.exchange/) and [Demo site](https://demo.delta.exchange/).
