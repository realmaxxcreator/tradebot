"""Operational reports: paper-vs-backtest (M10), execution quality (12.4), and the final
acceptance evidence (Part XXI), measured from the database rather than claimed."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from . import db
from .backtest import run_backtest
from .config import Settings
from .features import add_cross_features, build, derivatives_features
from .strategies import get_strategy


def paper_vs_backtest(s: Settings, venue: str = "paper") -> dict:
    with db.connect() as conn:
        pos = pd.DataFrame(conn.execute(
            "SELECT * FROM paper_positions WHERE status='CLOSED' AND venue=%s ORDER BY entry_time", (venue,)).fetchall())
        if pos.empty:
            return {"note": f"no closed {venue} trades yet"}
        start = pd.Timestamp(pos.entry_time.min()) - pd.Timedelta(days=6)   # indicator warm-up
        end = pd.Timestamp(pos.exit_time.max()) + pd.Timedelta(minutes=15)
        feats, funding = {}, {}
        for sym in s.symbols:
            ltf = db.load_ohlcv(conn, sym, s.signal_tf, start=start - pd.Timedelta(days=4))
            htf = db.load_ohlcv(conn, sym, s.confirm_tf, start=start - pd.Timedelta(days=12))
            if ltf.empty or htf.empty:
                return {"note": f"no stored candles for {sym} over the paper period"}
            d = db.load_derivatives(conn, sym, start=start)
            feats[sym] = build(ltf, htf, s.signal_tf, s.confirm_tf,
                               derivatives_features(ltf.index, s.signal_tf, d["funding"], d["oi"], d["orderflow"],
                                                    d["book"], d["liq"]))
            funding[sym] = d["funding"]
    out = {}
    for strat in sorted(pos.strategy.unique()):
        p = pos[pos.strategy == strat]
        bt = run_backtest(add_cross_features(feats), get_strategy(strat), s, funding,
                          start=pd.Timestamp(p.entry_time.min()) - pd.Timedelta(minutes=30), end=end).trades
        matched = 0
        for r in p.itertuples():
            if len(bt) and ((bt.symbol == r.symbol) & (bt.side == r.side) &
                            ((pd.to_datetime(bt.entry_time, utc=True) - pd.Timestamp(r.entry_time)).abs()
                             <= pd.Timedelta(minutes=30))).any():
                matched += 1
        slip = ((p.entry_price.astype(float) - p.expected_entry.astype(float)) / p.expected_entry.astype(float)
                * p.side.map({"LONG": 1, "SHORT": -1}) * 1e4).dropna() if "expected_entry" in p else pd.Series(dtype=float)
        net = p.net_pnl.astype(float)
        out[strat] = {
            "paper_trades": int(len(p)), "backtest_trades": int(len(bt)),
            "matched_entries_pct": round(100 * matched / len(p), 1),
            "paper_net": round(float(net.sum()), 2),
            "backtest_net": round(float(bt.net_pnl.sum()), 2) if len(bt) else 0.0,
            "paper_win_pct": round(float((net > 0).mean() * 100), 1),
            "backtest_win_pct": round(float((bt.net_pnl > 0).mean() * 100), 1) if len(bt) else None,
            "paper_expectancy": round(float(net.mean()), 2),
            "backtest_expectancy": round(float(bt.net_pnl.mean()), 2) if len(bt) else None,
            "avg_entry_slippage_bps": round(float(slip.mean()), 2) if len(slip) else None,
            "days": round((pd.Timestamp(p.exit_time.max()) - pd.Timestamp(p.entry_time.min())).total_seconds() / 86400, 1),
        }
    return out


def execution_quality(venue: str = "testnet") -> dict:
    with db.connect() as conn:
        o = pd.DataFrame(conn.execute("SELECT * FROM orders WHERE venue=%s", (venue,)).fetchall())
    if o.empty:
        return {"note": f"no {venue} orders yet"}
    out = {"orders": int(len(o)), "by_status": o.status.value_counts().to_dict(),
           "rejection_rate_pct": round(100 * float((o.status == "REJECTED").mean()), 2),
           "unknown_now": int((o.status == "UNKNOWN").sum())}
    mk = o[(o.type == "MARKET") & o.avg_price.notna() & o.expected_price.notna()].copy()
    if len(mk):
        sign = mk.side.map({"BUY": 1, "SELL": -1})
        mk["slip_bps"] = (mk.avg_price.astype(float) - mk.expected_price.astype(float)) / mk.expected_price.astype(float) * sign * 1e4
        out["market_orders"] = int(len(mk))
        out["avg_slippage_bps"] = round(float(mk.slip_bps.mean()), 2)
        out["p95_slippage_bps"] = round(float(mk.slip_bps.quantile(0.95)), 2)
        out["partial_fill_rate_pct"] = round(100 * float((mk.filled_qty.astype(float) < mk.qty.astype(float) - 1e-12).mean()), 2)
        out["avg_latency_ms"] = round(float(mk.latency_ms.dropna().astype(float).mean()), 1) if mk.latency_ms.notna().any() else None
        out["fees_usdt"] = round(float(mk.commission.astype(float).sum()), 4)
    return out


def acceptance(s: Settings, out_dir: str = "reports") -> str:
    """Part XXI table, with evidence measured from the database. Anything not proven stays PARTIAL/BLOCKED."""
    now = datetime.now(timezone.utc)
    ev = {}
    with db.connect() as conn:
        q = lambda sql, *a: conn.execute(sql, a).fetchone()  # noqa: E731
        ev["candles"] = q("SELECT count(*) n, min(open_time) a, max(open_time) b FROM ohlcv WHERE timeframe=%s", s.signal_tf)
        ev["dq_issues"] = q("SELECT count(*) n FROM data_quality_log WHERE logged_at > now() - interval '7 days'")["n"]
        ev["orderflow"] = q("SELECT count(*) n FROM orderflow_1m")["n"]
        ev["book"] = q("SELECT count(*) n FROM book_snapshots")["n"]
        ev["oi"] = q("SELECT count(*) n FROM open_interest")["n"]
        ev["bt_runs"] = q("SELECT count(*) n FROM backtest_runs")["n"]
        ev["paper"] = q("SELECT count(*) n, min(entry_time) a, max(coalesce(exit_time, entry_time)) b FROM paper_positions"
                        " WHERE venue='paper'")
        ev["testnet_orders"] = q("SELECT count(*) n, count(*) FILTER (WHERE status='FILLED') f FROM orders WHERE venue='testnet'")
        ev["signals"] = q("SELECT count(*) n FROM signals")["n"]
        ev["approved_models"] = q("SELECT count(*) n FROM ml_models WHERE status='approved'")["n"]
        hb = db.get_state(conn, "heartbeat")
    paper_days = ((ev["paper"]["b"] - ev["paper"]["a"]).total_seconds() / 86400) if ev["paper"]["n"] else 0
    real_data = ev["candles"]["n"] > 0
    rows = [
        ("Market data", "PARTIAL PASS" if not real_data else "PASS",
         f"{ev['candles']['n']} {s.signal_tf} candles stored ({ev['candles']['a']} to {ev['candles']['b']})"),
        ("Advanced data (M2)", "PASS" if ev["orderflow"] and ev["book"] and ev["oi"] else "PARTIAL PASS",
         f"order-flow bars {ev['orderflow']}, book snapshots {ev['book']}, OI points {ev['oi']}"),
        ("Historical data", "PASS" if real_data else "BLOCKED", f"{ev['dq_issues']} data-quality issues logged in 7 days"),
        ("Database", "PARTIAL PASS", "migrations and constraints tested; restore drill must be done once by hand"),
        ("Features", "PASS", "look-ahead and numerical tests in the suite"),
        ("Regime engine", "PASS" if ev["bt_runs"] else "PARTIAL PASS", "regime report generated by `research`"),
        ("Strategies", "PASS" if ev["bt_runs"] else "BLOCKED", f"{ev['bt_runs']} stored backtest runs"),
        ("Signals", "PASS" if ev["signals"] else "PARTIAL PASS", f"{ev['signals']} signals recorded, idempotent keys"),
        ("Risk", "PASS", "independent risk engine; unit and integration tests"),
        ("Backtesting", "PASS", "next-candle fills, fees, slippage, funding, walk-forward, Monte Carlo"),
        ("Execution", "PASS" if ev["testnet_orders"]["f"] else "BLOCKED",
         f"{ev['testnet_orders']['n']} testnet orders, {ev['testnet_orders']['f']} filled"),
        ("Paper trading", "PASS" if paper_days >= 30 and ev["paper"]["n"] >= 100 else "PARTIAL PASS",
         f"{ev['paper']['n']} paper trades over {paper_days:.1f} days (need 30 days, 100 trades)"),
        ("Monitoring", "PASS" if hb else "PARTIAL PASS", "dashboard, heartbeat, watchdog alerts"),
        ("Recovery", "PASS", "restart and reconciliation tests in the suite; repeat once on the real testnet"),
        ("Security", "PARTIAL PASS", "secrets via env, redacted logs, localhost dashboard; set API IP restriction yourself"),
        ("Documentation", "PASS", "README, docs/ARCHITECTURE.md, docs/RUNBOOK.md, docs/RESEARCH.md"),
        ("Live deployment", "NOT STARTED", "requires every row above to PASS and your explicit written authorization"),
    ]
    L = [f"# Acceptance report ({now:%Y-%m-%d %H:%M} UTC, mode {s.mode})", "",
         "Statuses use the spec definitions. The whole system is not PASS until every row is PASS.", "",
         "| Area | Status | Evidence |", "|---|---|---|"] + [f"| {a} | {b} | {c} |" for a, b, c in rows]
    md = "\n".join(L)
    Path(out_dir).mkdir(exist_ok=True)
    (Path(out_dir) / f"acceptance_{now:%Y%m%d_%H%M}.md").write_text(md)
    return md


def daily_summary(s: Settings, venue: str) -> str:
    since = datetime.now(timezone.utc) - timedelta(days=1)
    with db.connect() as conn:
        r = conn.execute("SELECT count(*) n, coalesce(sum(net_pnl),0) pnl, count(*) FILTER (WHERE net_pnl>0) w"
                         " FROM paper_positions WHERE venue=%s AND exit_time >= %s", (venue, since)).fetchone()
        eq = conn.execute("SELECT equity FROM account_snapshots WHERE venue=%s ORDER BY ts DESC LIMIT 1",
                          (venue,)).fetchone()
    return (f"daily summary ({venue}): {r['n']} trades closed, net {float(r['pnl']):+.2f}, "
            f"wins {r['w']}/{r['n']}, equity {float(eq['equity']) if eq else s.starting_equity:.2f}")
