# Research log

## 2026-12-13 · Real Binance data, intraday strategies (no edge found)

**Data:** Binance USD-M 15m candles and funding, fetched through the site's read-only relay in Mumbai.
ETHUSDT 13 Dec 2024 to 13 Dec 2026 (70,081 candles). BTCUSDT 13 Dec 2024 to 19 Jun 2025 and
29 Jun to 13 Dec 2026 (34,081 candles; the year in between could not be downloaded in this session).
Costs: taker 0.05% per side, 2 bps slippage per fill, real funding. Next-candle-open entries,
stop-first when stop and target are hit in the same candle.

**Method:** to measure raw edge, the account-level halts (daily/weekly loss, 5% drawdown,
3 losses in a row) were switched off; every other rule stayed. Development set: ETH Dec 2024 to
Mar 2026. Hold-out: ETH Apr to Dec 2026 and both BTC periods, used once, after choosing.

**Current strategies (v1.0), ETH development set, halts off**

| Strategy | Trades | Net % | Profit factor | Max DD % | Fees $ |
|---|---|---|---|---|---|
| trend | 453 | -21.3 | 0.66 | -22.6 | 1,187 |
| breakout | 629 | -28.2 | 0.68 | -28.5 | 1,958 |
| momentum | 919 | -34.6 | 0.69 | -35.8 | 2,371 |
| hybrid | 782 | -40.2 | 0.59 | -41.0 | 1,931 |

With the normal halts on, all six strategies stop out at the 5% drawdown limit on every period.

**New ideas tried (development set):** trend pullback with a trailing stop instead of a fixed
target; 5-hour and 12-hour breakouts with the 1-hour trend; today's-range breakout; 07:00-20:00 UTC
entries only; 24-hour cooldown. Best results were break-even (profit factor 0.97 to 1.04).

**Hold-out (never seen while choosing)**

| Candidate | Period | Trades | Net % | PF | Net % at 2x costs |
|---|---|---|---|---|---|
| 12h breakout, stop 3 ATR, trail 3 ATR | ETH Apr-Dec 2026 | 83 | -4.3 | 0.46 | -6.0 |
| | BTC Dec 2024-Jun 2025 | 90 | -3.3 | 0.68 | -5.6 |
| | BTC Jul-Dec 2026 | 66 | -4.1 | 0.47 | -5.7 |
| Today's-range breakout, stop 3, trail 4 | ETH Apr-Dec 2026 | 86 | -1.5 | 0.87 | -3.9 |
| | BTC Dec 2024-Jun 2025 | 79 | -1.3 | 0.87 | -3.7 |
| | BTC Jul-Dec 2026 | 63 | -3.8 | 0.53 | -5.3 |

**Conclusion:** no tested intraday 15-minute strategy clears trading costs out of sample. The
development-set winners were noise. Nothing here is approved for paper or live trading.
Kept from this round: trailing stops, re-entry cooldown (spec 10.3), 12-hour and today's-range
features (feature set fs-2.1). Next: lower costs (maker entries), more data, and only with the
owner's decision a review of the intraday-only rule.
