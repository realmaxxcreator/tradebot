"""Strategy comparison: in-sample vs out-of-sample, cost stress, Monte Carlo, baselines,
and an explicit evidence gate. Writes a Markdown + JSON report."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import db
from .backtest import dataset_hash, monte_carlo_dd, run_backtest
from .config import Settings
from .features import add_cross_features, build, derivatives_features
from .strategies import get_strategy

MIN_TRADES_TOTAL = 300
MIN_TRADES_OOS = 100


def load_features(s: Settings) -> tuple[dict, dict, dict]:
    feats, raw, funding = {}, {}, {}
    with db.connect() as conn:
        for sym in s.symbols:
            ltf = db.load_ohlcv(conn, sym, s.signal_tf)
            htf = db.load_ohlcv(conn, sym, s.confirm_tf)
            if ltf.empty or htf.empty:
                raise SystemExit(f"No data for {sym}. Run: python -m tradebot download")
            raw[sym] = ltf
            d = db.load_derivatives(conn, sym)
            extra = derivatives_features(ltf.index, s.signal_tf, d["funding"], d["oi"], d["orderflow"],
                                         d["book"], d["liq"])
            feats[sym] = build(ltf, htf, s.signal_tf, s.confirm_tf, extra)
            funding[sym] = d["funding"]
    return add_cross_features(feats), raw, funding


def _stressed(s: Settings) -> Settings:
    return s.model_copy(update={"taker_fee": s.taker_fee * 2, "slippage_bps": s.slippage_bps * 2})


def compare(s: Settings, feats: dict, raw: dict, funding: dict, split: float = 0.7,
            save_db: bool = True, out_dir: str = "reports") -> dict:
    times = sorted(set().union(*[df.index for df in feats.values()]))
    cut = times[int(len(times) * split)]
    ds_hash = dataset_hash(raw)
    report: dict = {"generated_at": datetime.now(timezone.utc).isoformat(), "dataset_hash": ds_hash,
                    "symbols": s.symbols, "data_start": str(times[0]), "data_end": str(times[-1]),
                    "split_at": str(cut), "fees": {"taker": s.taker_fee, "slippage_bps": s.slippage_bps},
                    "strategies": {}}

    # Baseline: buy & hold over the out-of-sample window (reference only, not intraday).
    bh = {}
    for sym, df in raw.items():
        oos = df[df.index >= cut]
        if len(oos) > 1:
            bh[sym] = round(float(100 * (oos.close.iloc[-1] / oos.open.iloc[0] - 1)), 2)
    report["baselines"] = {"no_trade_return_pct": 0.0, "buy_and_hold_oos_pct": bh}

    for name in s.strategies:
        strat = get_strategy(name)
        res = {}
        for seg, kw in {"in_sample": {"end": cut}, "out_of_sample": {"start": cut}}.items():
            r = run_backtest(feats, strat, s, funding, **kw)
            res[seg] = {**r.metrics, **monte_carlo_dd(r.trades, s)}
            if seg == "out_of_sample":
                rs = run_backtest(feats, strat, _stressed(s), funding, **kw)
                res["oos_cost_stress_2x"] = {k: rs.metrics.get(k) for k in
                                             ("return_pct", "profit_factor", "expectancy", "total_trades")}
            if save_db:
                _save(r, s, seg, ds_hash, kw)
        n_total = res["in_sample"]["total_trades"] + res["out_of_sample"]["total_trades"]
        n_oos = res["out_of_sample"]["total_trades"]
        oos = res["out_of_sample"]
        stress = res["oos_cost_stress_2x"]
        verdict = []
        if n_total < MIN_TRADES_TOTAL or n_oos < MIN_TRADES_OOS:
            verdict.append(f"INSUFFICIENT EVIDENCE ({n_total} total / {n_oos} OOS trades; "
                           f"need {MIN_TRADES_TOTAL} / {MIN_TRADES_OOS})")
        if oos.get("expectancy", 0) <= 0:
            verdict.append("FAIL: non-positive out-of-sample expectancy after costs")
        if (stress.get("expectancy") or 0) <= 0:
            verdict.append("WEAK: does not survive 2x costs")
        if not verdict:
            verdict.append("CANDIDATE: passes initial gates; continue to paper trading")
        res["verdict"] = verdict
        report["strategies"][name] = res

    out = Path(out_dir)
    out.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    (out / f"compare_{stamp}.json").write_text(json.dumps(report, indent=2, default=str))
    md = to_markdown(report)
    (out / f"compare_{stamp}.md").write_text(md)
    report["markdown"] = md
    return report


def _save(r, s: Settings, segment: str, ds_hash: str, kw: dict) -> None:
    try:
        with db.connect() as conn:
            eq = r.equity_curve
            run_id = conn.execute(
                "INSERT INTO backtest_runs (strategy, strategy_ver, symbols, start_time, end_time, segment,"
                " config, metrics, dataset_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (r.strategy, r.version, s.symbols, eq.index[0], eq.index[-1], segment,
                 s.model_dump_json(), json.dumps(r.metrics, default=str), ds_hash),
            ).fetchone()["id"]
            if len(r.trades):
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO backtest_trades (run_id, symbol, side, entry_time, exit_time, entry_price,"
                        " exit_price, qty, gross_pnl, fees, funding, net_pnl, exit_reason)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        [(run_id, t.symbol, t.side, t.entry_time, t.exit_time, t.entry_price, t.exit_price,
                          t.qty, t.gross_pnl, t.fees, t.funding, t.net_pnl, t.exit_reason)
                         for t in r.trades.itertuples()],
                    )
    except Exception as e:  # report still gets written; DB save is best effort
        print(f"[warn] could not save backtest run to DB: {e}")


def _f(v, nd=2):
    if v is None:
        return "-"
    if isinstance(v, float):
        return "inf" if v == float("inf") else f"{v:,.{nd}f}"
    return str(v)


def to_markdown(rep: dict) -> str:
    L = [f"# Strategy comparison ({rep['generated_at'][:16]} UTC)", "",
         f"Data: {rep['data_start'][:10]} to {rep['data_end'][:10]}, symbols {', '.join(rep['symbols'])}, "
         f"split at {rep['split_at'][:10]} (70% in-sample / 30% out-of-sample). Dataset hash `{rep['dataset_hash']}`.",
         f"Costs: taker fee {rep['fees']['taker']*100:.3f}% per fill, slippage {rep['fees']['slippage_bps']} bps per fill.",
         "", "| Strategy | Segment | Trades | Return % | Max DD % | Profit factor | Expectancy $ | Win % | Sharpe | Fees $ |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for name, r in rep["strategies"].items():
        for seg in ("in_sample", "out_of_sample"):
            m = r[seg]
            L.append(f"| {name} | {seg} | {m['total_trades']} | {_f(m['return_pct'])} | {_f(m['max_drawdown_pct'])} | "
                     f"{_f(m.get('profit_factor'))} | {_f(m.get('expectancy'))} | {_f(m.get('win_rate_pct'),1)} | "
                     f"{_f(m.get('sharpe'))} | {_f(m.get('total_fees'))} |")
    L += ["", "## Out-of-sample with 2x fees and slippage", "",
          "| Strategy | Trades | Return % | Profit factor | Expectancy $ |", "|---|---|---|---|---|"]
    for name, r in rep["strategies"].items():
        m = r["oos_cost_stress_2x"]
        L.append(f"| {name} | {m['total_trades']} | {_f(m['return_pct'])} | {_f(m['profit_factor'])} | {_f(m['expectancy'])} |")
    L += ["", "## Baselines", "", f"- No trade: 0.00%",
          f"- Buy & hold over the out-of-sample window (reference, not intraday): {rep['baselines']['buy_and_hold_oos_pct']}",
          "", "## Verdicts", ""]
    for name, r in rep["strategies"].items():
        L.append(f"- **{name}**: " + "; ".join(r["verdict"]))
    L += ["", "A verdict of CANDIDATE only means the strategy may proceed to 30 days of paper trading. "
          "It is not evidence of future profit."]
    return "\n".join(L)


# ====================================================================== M4: regime analysis
def regime_report(feats: dict, horizons=(4, 16)) -> dict:
    """How often each regime occurs, how long it lasts, and what price did next (validation that the
    labels mean something: trends should continue more often than ranges)."""
    from .regime import classify
    out = {}
    for sym, f in feats.items():
        labels = pd.Series([classify(r).label for r in f.to_dict("records")], index=f.index)
        f = f.assign(regime=labels)
        rows = {}
        runs = (labels != labels.shift()).cumsum()
        dur = labels.groupby(runs).agg(["first", "size"])
        for reg, grp in f.groupby("regime"):
            r = {"share_pct": round(100 * len(grp) / len(f), 2),
                 "avg_duration_bars": round(float(dur[dur["first"] == reg]["size"].mean()), 1)}
            for h in horizons:
                fwd = (f["close"].shift(-h) / f["close"] - 1).loc[grp.index].dropna()
                r[f"fwd{h}_mean_bps"] = round(float(fwd.mean() * 1e4), 2) if len(fwd) else None
                r[f"fwd{h}_abs_bps"] = round(float(fwd.abs().mean() * 1e4), 2) if len(fwd) else None
                r[f"fwd{h}_up_pct"] = round(float((fwd > 0).mean() * 100), 1) if len(fwd) else None
            rows[reg] = r
        trans = pd.crosstab(labels.shift(), labels, normalize="index").round(3)
        out[sym] = {"regimes": rows, "transitions": trans.to_dict()}
    return out


# ====================================================================== M5/M8: walk-forward
PARAM_GRID = {"stop_atr": [1.0, 1.5, 2.0], "reward_risk": [1.5, 2.0, 3.0]}


def _grid():
    import itertools
    keys = list(PARAM_GRID)
    return [dict(zip(keys, v)) for v in itertools.product(*PARAM_GRID.values())]


def walk_forward(s: Settings, feats: dict, funding: dict, strategy: str, train_days: int = 90,
                 test_days: int = 30, min_train_trades: int = 20) -> dict:
    """Rolling walk-forward: on each training window pick the parameter set with the best expectancy
    (only sets with enough trades), then trade the NEXT window with it, untouched. The stitched test
    windows are the honest out-of-sample record."""
    times = sorted(set().union(*[df.index for df in feats.values()]))
    start, end = times[0] + pd.Timedelta(days=5), times[-1]           # 5 days ~ indicator warm-up
    folds, cursor = [], start
    while cursor + pd.Timedelta(days=train_days + test_days) <= end + pd.Timedelta(minutes=15):
        tr0, tr1 = cursor, cursor + pd.Timedelta(days=train_days)
        te1 = tr1 + pd.Timedelta(days=test_days)
        best, best_exp = None, None
        for params in _grid():
            try:
                r = run_backtest(feats, get_strategy(strategy, **params), s, funding, start=tr0, end=tr1)
            except ValueError:
                continue
            m = r.metrics
            if m["total_trades"] >= min_train_trades and (best_exp is None or m["expectancy"] > best_exp):
                best, best_exp = params, m["expectancy"]
        if best is None:
            folds.append({"train": [str(tr0), str(tr1)], "test": [str(tr1), str(te1)], "params": None,
                          "note": "no parameter set had enough training trades"})
        else:
            r = run_backtest(feats, get_strategy(strategy, **best), s, funding, start=tr1, end=te1)
            folds.append({"train": [str(tr0), str(tr1)], "test": [str(tr1), str(te1)], "params": best,
                          "train_expectancy": round(best_exp, 4),
                          "test": {k: r.metrics.get(k) for k in ("total_trades", "return_pct", "expectancy",
                                                                 "profit_factor", "max_drawdown_pct", "win_rate_pct")},
                          "test_window": [str(tr1), str(te1)], "_trades": r.trades})
        cursor = cursor + pd.Timedelta(days=test_days)
    trades = [f.pop("_trades") for f in folds if "_trades" in f]
    allt = pd.concat([t for t in trades if len(t)], ignore_index=True) if any(len(t) for t in trades) else pd.DataFrame()
    agg = {"folds": len(folds), "oos_trades": int(len(allt)),
           "oos_net": round(float(allt.net_pnl.sum()), 2) if len(allt) else 0.0,
           "oos_expectancy": round(float(allt.net_pnl.mean()), 4) if len(allt) else None,
           "positive_folds": sum(1 for f in folds if isinstance(f.get("test"), dict) and (f["test"]["return_pct"] or 0) > 0),
           "param_changes": len({json.dumps(f["params"], sort_keys=True) for f in folds if f.get("params")})}
    return {"strategy": strategy, "train_days": train_days, "test_days": test_days, "grid": PARAM_GRID,
            "folds": folds, "aggregate": agg}


def sensitivity(s: Settings, feats: dict, funding: dict, strategy: str) -> dict:
    """Full-sample results for every parameter set. A robust edge is positive across most of the grid,
    not only at one lucky point."""
    rows = []
    for params in _grid():
        r = run_backtest(feats, get_strategy(strategy, **params), s, funding)
        m = r.metrics
        rows.append({**params, "trades": m["total_trades"], "expectancy": round(m.get("expectancy") or 0, 4),
                     "return_pct": round(m["return_pct"], 2), "max_dd_pct": round(m["max_drawdown_pct"], 2)})
    pos = sum(1 for r in rows if r["expectancy"] > 0 and r["trades"] >= 30)
    return {"strategy": strategy, "grid": rows, "positive_share": round(pos / len(rows), 2)}


def research_pack(s: Settings, feats: dict, raw: dict, funding: dict, out_dir: str = "reports",
                  walkforward: bool = True) -> str:
    """Everything for M4/M5/M8 in one Markdown document (plus JSON)."""
    rep = compare(s, feats, raw, funding, save_db=False, out_dir=out_dir)
    regimes = regime_report(feats)
    wf = {n: walk_forward(s, feats, funding, n) for n in s.strategies} if walkforward else {}
    sens = {n: sensitivity(s, feats, funding, n) for n in s.strategies}
    L = [rep["markdown"], "", "## Walk-forward (90-day train, 30-day test, rolling)", "",
         "| Strategy | Folds | OOS trades | OOS net $ | OOS expectancy $ | Positive folds | Distinct param sets |",
         "|---|---|---|---|---|---|---|"]
    for n, w in wf.items():
        a = w["aggregate"]
        L.append(f"| {n} | {a['folds']} | {a['oos_trades']} | {a['oos_net']} | {a['oos_expectancy']} | "
                 f"{a['positive_folds']}/{a['folds']} | {a['param_changes']} |")
    L += ["", "## Parameter sensitivity (full sample; share of the 9-point grid with positive expectancy and 30+ trades)", ""]
    for n, v in sens.items():
        L.append(f"- **{n}**: {int(v['positive_share'] * 100)}% of parameter sets positive")
    L += ["", "## Regime analysis", ""]
    for sym, r in regimes.items():
        L += [f"### {sym}", "", "| Regime | Share % | Avg duration (bars) | Next 4 bars mean (bps) | Next 16 bars mean (bps) | Up % (16) |",
              "|---|---|---|---|---|---|"]
        for reg, v in sorted(r["regimes"].items(), key=lambda kv: -kv[1]["share_pct"]):
            L.append(f"| {reg} | {v['share_pct']} | {v['avg_duration_bars']} | {v['fwd4_mean_bps']} | "
                     f"{v['fwd16_mean_bps']} | {v['fwd16_up_pct']} |")
        L.append("")
    md = "\n".join(L)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    Path(out_dir).mkdir(exist_ok=True)
    (Path(out_dir) / f"research_{stamp}.md").write_text(md)
    (Path(out_dir) / f"research_{stamp}.json").write_text(json.dumps(
        {"compare": {k: v for k, v in rep.items() if k != "markdown"}, "walk_forward": wf, "sensitivity": sens,
         "regimes": regimes}, indent=2, default=str))
    return md
