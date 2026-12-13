# Architecture

```
Binance REST (candles, funding, OI, long/short)      Binance WebSockets (/public depth, /market aggTrade, markPrice, forceOrder)
        │                                                     │
   downloader.py ──────────────┐                     collector.py (1m order-flow bars, book snapshots,
                               ▼                        premium/funding/basis, liquidations, data-quality log)
                     PostgreSQL + TimescaleDB  ◄──────────────┘
                               │
                features.py (fs-2.0, no look-ahead; HTF and derivatives aligned to decision time)
                               │
                regime.py (trend_up / trend_down / range / transition / high_vol / unstable)
                               │
          strategies/ (trend, breakout, mean_reversion, momentum, order_flow, hybrid) — propose only
                               │
          [optional ML filter: approved model only, can veto, never create]
                               │
                risk.py (independent: sizing, leverage, daily/weekly/drawdown, streak, cutoff, correlation, staleness)
                               │
        ┌──────────────────────┼─────────────────────────────┐
  backtest.py            trader.py + SimBroker          trader.py + BinanceBroker (testnet)
  (history)              (paper: simulated fills)       (orders, algo stop/target, reconciliation)
                               │
           dashboard · watchdog alerts · reports · audit log · encrypted backups
```

## Principles

- **One code path.** The backtester, paper trader and testnet executor share the strategy, risk,
  sizing and exit logic. Only the data source and the fill adapter (broker) differ.
- **Risk is independent.** Strategies return a proposal (direction, stop, target). Only the risk
  engine sizes and approves. The ML filter can only veto.
- **No look-ahead.** Decisions use closed candles. Higher-timeframe and derivatives data are joined
  "as of" the decision time. Swings are known only after they are confirmed. Tests enforce all of this.
- **Exchange is the source of truth.** In testnet mode, startup reconciles positions and orders
  with Binance before any new entry; unknown order outcomes are queried, never resent.
- **Everything is recorded.** Signals (with feature snapshots and the reject reason), orders with every
  state transition, positions, risk events, audit log of operator actions, equity snapshots.

## Order lifecycle (testnet)

`CREATED → RISK_APPROVED → SUBMITTED → ACKNOWLEDGED → PARTIALLY_FILLED → FILLED`, or
`CANCELLED / REJECTED / EXPIRED`, or `UNKNOWN` → reconciliation by client order id.

1. Entry: MARKET order with a unique `newClientOrderId`, recorded before sending.
2. Timeout or HTTP 5xx "Unknown error" → `UNKNOWN` → query by client id: found → real state;
   "order does not exist" → `REJECTED` (it never reached the engine). Never resent blindly.
3. Partial fill: wait up to `TB_ORDER_FILL_TIMEOUT_S`, cancel the remainder, keep the filled quantity.
4. Protection: `STOP_MARKET` and `TAKE_PROFIT_MARKET` algo orders with `closePosition=true`,
   mark-price trigger and price protection. If the stop cannot be placed, the position is closed at once.
5. Every cycle: position checked on the exchange. Flat → find which protective order triggered,
   take the real fill prices and commissions from `userTrades`, cancel the other order.
6. Exits by the bot (cutoff, time, manual, emergency): cancel algo orders, reduce-only MARKET.

## Startup sequence (spec 17.3)

Load config → migrate/verify DB → exchange filters → restore risk state and open positions →
(testnet) time sync, one-way mode check, leverage and isolated margin, resolve pending/UNKNOWN orders,
reconcile each symbol (closed while offline → book it; unknown position → close it and alert;
qty mismatch → adopt exchange qty; missing stop → re-place) → only if all of this is OK are new
entries allowed. The result is shown as "Reconciliation" on the dashboard and in `health`.

## Data model (main tables)

`ohlcv`, `funding_rates`, `orderflow_1m`, `book_snapshots`, `premium_index`, `liquidations`,
`open_interest`, `positioning_stats`, `data_quality_log`, `signals`, `orders`, `order_events`,
`paper_positions` (paper and testnet, by `venue`), `account_snapshots`, `risk_events`, `audit_log`,
`backtest_runs`, `backtest_trades`, `ml_models`, `system_state`.

## Deliberate differences from the spec

- **Redis** is not used. PostgreSQL holds all state and the services poll it; at this scale (2 symbols,
  15 s loop) an event bus adds failure modes without benefit.
- **Raw trades** are not stored; 1-minute aggressor bars keep what the features use.
- **Order book**: Binance's partial-depth stream (top 20, every 500 ms) gives consistent snapshots, so no
  local book is rebuilt from diffs; sequence breaks are still detected and logged.
- **XGBoost** is not a dependency; scikit-learn's gradient boosting covers the same model family.
- **Live mode** does not exist (see README).
