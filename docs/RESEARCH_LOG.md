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

## 2026-12-13 · Owner's "$200-$300 a day, 70% win rate" experiment

**Rules tested (aggressive profile, paper only):** 2% risk per trade, up to 10x leverage, stop for the
day at +2.5% (about $250 on $10k) or -3%, 3 losses in a row stops the day, account stop at -50%.
**Strategy `scalp` v0.1:** trend pullbacks in trends, fading stretched moves otherwise; target 0.5 x the
stop distance (small, quick wins), stop 1.5 ATR, 4-hour limit. Variants with 0.3x and 1x targets too.

| Period | Costs | Trades | Win % | $10k became | Max DD % | Days at +$250 |
|---|---|---|---|---|---|---|
| ETH 24 months | real | 172 | 64 | 5,362 | -50 | 0 |
| ETH 24 months | none | 446 | 63 | 5,942 | -50 | 15 |
| BTC Dec 2024-Jun 2025 | real | 159 | 62 | 4,986 | -50 | 0 |
| BTC Dec 2024-Jun 2025 | none | 346 | 70 | 13,774 | -17 | 32 |
| BTC Jul-Dec 2026 | real | 136 | 46 | 4,951 | -50 | 0 |
| BTC Jul-Dec 2026 | none | 332 | 69 | 12,948 | -18 | 25 |

Every variant with real costs hit the -50% account stop. Without fees and slippage the same rules
made money on BTC with a 69-70% win rate: costs are the whole difference. Small targets make it worse,
because the fee is a bigger share of a small win. Added to the website for paper testing only,
labelled experimental; the profile is refused for testnet and live by the settings validation.

## 2026-12-14 · Owner's four strategy families, and gold

Rules written once, not tuned: `trend_pullback`, `session_breakout`, `range_fade`, `swing` (holds overnight,
owner's decision), `smc` (liquidity sweep + structure shift). $1,000, 5x leverage, three periods (ETH 24m,
BTC Dec 2024-Jun 2025, BTC Jul-Dec 2026). Total P&L over the three tests, careful mode (0.25% risk):

| Strategy | Market-order fees | Limit-order fees | Aggressive (2% risk) |
|---|---|---|---|
| swing | -8 | -2 | -108 |
| trend_pullback | -363 | -56 | -1,327 |
| smc | -149 | -66 | -996 |
| session_breakout | -225 | -117 | -1,103 |
| range_fade | -190 | -118 | -906 |
| trend (spec v1.0, for comparison) | -362 | -73 | -1,076 |

None is profitable. Gold (Binance XAUUSDT perpetual, listed January 2026) was added to the website so these
can be run on gold in the browser; it could not be tested here because the research sandbox has no route to
Binance or another gold data source.

### Gold (added 2026-12-14, owner-approved data job)

Data: 2 years of 15m XAU/USD from Dukascopy's public history (`gold-data` workflow, saved on the
`research-data` branch), 47,178 candles, Dec 2024-Dec 2026. Binance's fee and slippage model was kept; no
funding. Same $1,000 / 5x setup. P&L after 2 years:

| Strategy | Market-order fees | Limit-order fees | Aggressive |
|---|---|---|---|
| session_breakout | -81 | +8 | -508 |
| swing | -5 | +1 | -42 |
| smc | -80 | -3 | -502 |
| breakout | -272 | -44 | -491 |
| trend_pullback | -280 | -61 | -507 |
| mean_reversion | -156 | -84 | -504 |
| range_fade | -199 | -112 | -501 |
| trend | -305 | -125 | -504 |
| momentum | -399 | -139 | -501 |
| hybrid | -466 | -207 | -504 |
| scalp | -501 | -340 | -504 |
| order_flow | no trades: forex data has no buyer/seller split | | |

Gold moves less than crypto per candle, so fees take a bigger share; nothing clears costs.
