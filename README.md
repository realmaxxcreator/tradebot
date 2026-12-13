# Tradebot

An intraday research, paper-trading and **testnet** execution platform for Binance USDⓈ-M futures
(BTCUSDT, ETHUSDT), built to the "Trading Platform" master spec.

**There is no live (real-money) mode in this build.** The config refuses `TB_MODE=live`. Live trading
(spec M12) needs every acceptance item to pass plus your explicit written authorization, and then a
deliberate code change.

| You want to… | Read |
|---|---|
| Install and run it (your computer or a server) | **Quick start** below, then [docs/RUNBOOK.md](docs/RUNBOOK.md) |
| Understand how it works | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Judge whether a strategy is any good | [docs/RESEARCH.md](docs/RESEARCH.md) |
| See what is proven and what is not | [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) (or `docker compose run --rm cli acceptance`) |

## What's inside

| Layer | Module | Spec |
|---|---|---|
| Candles + funding download, gap repair | `tradebot/data/downloader.py` | M1 |
| WebSocket collector: order-flow bars, order book, mark price/funding/basis, liquidations, open interest, long/short | `tradebot/data/collector.py` | M2 |
| Feature store fs-2.0: ~50 features incl. MACD, stochastic, swings/BOS/CHoCH, realized vol, volume delta/CVD, funding/OI/book/liquidation features | `tradebot/features.py` | M3 |
| Regime engine + historical regime analysis | `tradebot/regime.py`, `research.py` | M4 |
| 6 strategy families: trend, breakout, mean reversion, momentum, order flow, hybrid | `tradebot/strategies/` | M5 |
| Signals: multi-timeframe, idempotent, versioned, audit snapshot | `tradebot/trader.py` | M6 |
| Independent risk engine | `tradebot/risk.py` | M7 |
| Backtester, walk-forward, sensitivity, Monte Carlo, cost stress | `backtest.py`, `research.py` | M8 |
| Testnet execution: order state machine, UNKNOWN reconciliation, exchange-side stop/target, partial fills, startup reconciliation | `tradebot/execution/` | M9 |
| Paper trading + paper-vs-backtest report | `paper.py`, `reports.py` | M10 |
| Dashboard, alerts (Telegram/webhook), watchdog, encrypted backups, health checks, audit log, CI | `dashboard/`, `ops.py`, `scripts/` | M11 |
| ML trade-quality filter (research only, approval-gated) | `tradebot/ml.py` | Part IX |
| Browser lab (same engine in Pyodide), deployed on Vercel from `web/lab` | `web/runner.py`, `web/lab/` | – |

## Quick start (any computer with Docker Desktop)

```bash
cp .env.example .env            # then set the three passwords in .env
docker compose build
docker compose up -d db
docker compose run --rm cli migrate
docker compose run --rm --entrypoint pytest cli -q          # unit tests

docker compose run --rm cli download --days 365            # 1 year of 15m + 1h candles and funding
docker compose run --rm cli quality
docker compose run --rm cli backfill-derivs                # 30 days of open interest + long/short
docker compose run --rm cli research                       # compare + walk-forward + sensitivity + regimes

docker compose up -d collector watchdog backup dashboard paper
```
Dashboard: http://localhost:8501 (on a server: `ssh -L 8501:localhost:8501 user@server`).

Testnet (after you are happy with paper): put testnet keys in `.env`, then
`docker compose --profile testnet up -d testnet`. See the runbook.

## Commands

`docker compose run --rm cli <command>`:

| Group | Commands |
|---|---|
| Data | `migrate`, `download --days N`, `quality`, `backfill-derivs`, `collect` |
| Research | `compare`, `backtest --strategy S`, `research`, `walkforward --strategy S`, `regimes` |
| Trading | `paper`, `testnet` (normally run as services) |
| Operate | `status`, `health`, `kill [--flatten]`, `resume`, `flatten`, `close SYMBOL`, `cancel-orders`, `pause S`, `unpause S`, `emergency`, `reset-risk`, `switch-to-paper` |
| Reports | `paper-report [--venue testnet]`, `exec-report`, `acceptance` |
| ML | `ml-report --strategy S`, `ml-train --strategy S`, `ml-approve NAME VERSION --by YOU`, `ml-retire`, `ml-drift` |

## Tests

```bash
docker compose run --rm --entrypoint pytest cli -q                     # unit tests
# all tests incl. PostgreSQL, fake exchange and WebSocket round trip: see docs/RUNBOOK.md "Run every test"
```
54 tests: features (look-ahead), risk, exits, backtest timing, walk-forward, the testnet order engine
against a fake Binance (unknown outcomes, partial fills, triggered stops, restart reconciliation,
signing), the WebSocket collector against a local server, paper trading end to end, reports, CLI
controls and the acceptance report. CI runs them on every push (`.github/workflows/ci.yml`).

## Browser lab on Vercel

`web/lab/` is a static site (the Vercel project's root directory). It loads Python in the browser
(Pyodide) and runs the real engine on sample data or Binance CSV files you upload: backtests,
walk-forward, regimes, paper replay and the test suite. After changing code, run
`python scripts/build_lab.py` so the lab ships the new source (CI checks this).
Vercel cannot run the bot itself (long-running processes, WebSockets, PostgreSQL); that runs on your
computer with Docker.

## Honest limits

- The sandbox this was built in could not reach Binance. Every exchange path is tested against fakes;
  the first real runs (`download`, `collect`, `testnet`) happen on your machine.
- Binance changes its API. This build follows the docs as of December 2026: conditional orders through
  `/fapi/v1/algoOrder`, WebSocket streams under `/public` and `/market`, testnet REST
  `https://demo-fapi.binance.com`.
- Nothing here guarantees profit. Most intraday strategies fail after costs; the research tools are
  there to tell you so before money is at risk.
