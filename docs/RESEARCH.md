# Research guide: is a strategy good enough?

Run `docker compose run --rm cli research` after downloading data. It writes `reports/research_*.md`
and `.json` with four parts.

## 1. In-sample / out-of-sample comparison
First 70% of the data: in-sample. Last 30%: out-of-sample, which the strategy never "saw".
Costs: taker fee and slippage on every fill, funding at the 8-hourly times, plus a second run at **2x
costs**. Baselines: no trade (0%) and buy & hold (reference only).

Verdicts:
- **CANDIDATE**: positive out-of-sample expectancy, still positive at 2x costs, ≥300 trades total and
  ≥100 out-of-sample. Only this earns 30 days of paper trading.
- **WEAK**: dies at 2x costs. **FAIL**: negative out-of-sample. **INSUFFICIENT EVIDENCE**: too few trades.

## 2. Walk-forward (the most honest number)
Rolling: pick the best of 9 parameter sets (stop 1.0/1.5/2.0 ATR × reward 1.5/2/3 R) on 90 days,
then trade the next 30 days with it untouched; slide 30 days; repeat. Read **OOS expectancy** and
**positive folds**. A real edge is positive in most folds, not one lucky month.

## 3. Parameter sensitivity
Every parameter set on the full sample. If only one or two of nine are positive, the "edge" is
probably noise fitted to the data.

## 4. Regime analysis
How often each regime happens, how long it lasts and what price did next. Trends should continue more
often than ranges; if they don't, the regime labels add nothing for that symbol.

## ML filter (optional, Part IX)
`ml-report --strategy S` labels each backtest trade win/loss and tests logistic regression, random
forest and gradient boosting with purged chronological walk-forward. A model is "useful" only with
AUC > 0.55 **and** higher filtered expectancy than taking every trade, over ≥30 trades.
`ml-train` registers it as a *candidate*. Use requires paper trading, then
`ml-approve NAME VERSION --by YOU`, then `TB_ML_FILTER_MODEL=NAME:VERSION`. Check `ml-drift` monthly
(PSI > 0.25 on important features = retrain or retire).

## From research to money (the gates)
1. CANDIDATE on real data, positive walk-forward, robust sensitivity.
2. 30+ days paper, 100+ trades, `paper-report` close to the backtest (matched entries ≥70%, similar
   expectancy and win rate).
3. Testnet: same strategy, `exec-report` slippage and rejection rates acceptable, restart and kill
   switch tested live.
4. Only then a written decision about live trading with minimal capital (not available in this build).
