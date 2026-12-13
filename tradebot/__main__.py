"""Command line: python -m tradebot <command>   (in Docker: docker compose run --rm cli <command>)"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tradebot", description="Research, paper trading and testnet execution.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = lambda n, h: sub.add_parser(n, help=h)  # noqa: E731

    add("migrate", "create/upgrade the database schema")
    p = add("download", "backfill historical candles and funding"); p.add_argument("--days", type=int, default=365)
    add("quality", "check candles for gaps/duplicates and re-download gaps")
    p = add("backfill-derivs", "backfill open interest and long/short history (max 30 days)")
    p.add_argument("--days", type=int, default=30)
    add("collect", "run the advanced market data collector (WebSockets + REST), forever")
    add("compare", "backtest all strategies in-sample / out-of-sample, with cost stress")
    p = add("backtest", "backtest one strategy"); p.add_argument("--strategy", required=True)
    p = add("research", "full research pack: compare + walk-forward + sensitivity + regimes")
    p.add_argument("--no-walkforward", action="store_true")
    add("regimes", "historical regime analysis")
    p = add("walkforward", "rolling walk-forward for one strategy"); p.add_argument("--strategy", required=True)
    p.add_argument("--train-days", type=int, default=90); p.add_argument("--test-days", type=int, default=30)
    add("paper", "run the paper trader (simulated fills), forever")
    add("testnet", "run the Binance TESTNET executor (needs TB_MODE=testnet and testnet keys), forever")
    add("status", "heartbeat, risk state, open positions")
    p = add("health", "exit 0 if healthy, 1 otherwise (used by the Docker healthcheck)")
    p.add_argument("--venue", default=None)
    add("watchdog", "alert when the trader or collector stops, plus a daily summary, forever")
    p = add("kill", "stop new entries"); p.add_argument("--flatten", action="store_true")
    add("resume", "allow new entries again")
    add("flatten", "close all positions (entries stay as they are)")
    p = add("close", "close one position"); p.add_argument("symbol")
    add("cancel-orders", "cancel pending orders that do not belong to an open position")
    add("emergency", "emergency shutdown: halt, disable entries, close everything")
    p = add("pause", "pause a strategy"); p.add_argument("strategy")
    p = add("unpause", "unpause a strategy"); p.add_argument("strategy")
    add("switch-to-paper", "testnet only: close everything and stop entries before restarting in paper mode")
    add("reset-risk", "explicit reset after a drawdown / weekly halt")
    p = add("paper-report", "compare paper (or testnet) trades with a backtest of the same period")
    p.add_argument("--venue", default="paper")
    add("exec-report", "execution quality of testnet orders")
    add("acceptance", "write the acceptance report with measured evidence")
    add("alert-test", "send one test alert to Telegram / webhook and say whether it went out")
    p = add("ml-train", "train + evaluate an ML filter, register it as a CANDIDATE")
    p.add_argument("--strategy", required=True); p.add_argument("--model", default="gradient_boosting")
    p = add("ml-report", "evaluate ML filters for a strategy without registering")
    p.add_argument("--strategy", required=True)
    p = add("ml-approve", "approve a candidate model (spec 9.4: only after paper trading)")
    p.add_argument("name"); p.add_argument("version"); p.add_argument("--by", required=True)
    p = add("ml-retire", "retire a model"); p.add_argument("name"); p.add_argument("version")
    p = add("ml-drift", "feature drift (PSI) of recent signals vs the model's training data")
    p.add_argument("name"); p.add_argument("version")
    args = ap.parse_args(argv)

    from . import db
    from .config import get_settings
    from .ops import Alerter, audit, health, setup_logging
    s = get_settings()
    setup_logging(s)

    def state(**kv):
        with db.connect() as conn:
            for k, v in kv.items():
                db.set_state(conn, k, v)
            audit(conn, "cli", args.cmd, kv)
        print("ok")

    c = args.cmd
    if c == "alert-test":  # needs no database
        a = Alerter(s, dedupe_s=0)
        if not a.enabled:
            print("no alert channel set: fill TB_TELEGRAM_BOT_TOKEN + TB_TELEGRAM_CHAT_ID in .env")
            return 1
        ok = a.send("info", "test alert: if you can read this, alerts work")
        print("sent: check Telegram" if ok else "FAILED: check the token, the chat id, and that you messaged the bot first")
        return 0 if ok else 1
    if c == "migrate":
        print("applied:", db.migrate() or "nothing (up to date)")
    elif c == "download":
        from .data.binance import BinanceClient
        from .data.downloader import backfill_funding, backfill_klines
        db.migrate()
        bc = BinanceClient("https://fapi.binance.com")
        start = datetime.now(timezone.utc) - timedelta(days=args.days)
        for sym in s.symbols:
            for tf in (s.signal_tf, s.confirm_tf):
                print(sym, tf, "rows:", backfill_klines(bc, sym, tf, start))
            print(sym, "funding rows:", backfill_funding(bc, sym, start))
    elif c == "quality":
        from .data.binance import BinanceClient
        from .data.downloader import check_quality, repair_gaps
        bc = BinanceClient("https://fapi.binance.com")
        for sym in s.symbols:
            for tf in (s.signal_tf, s.confirm_tf):
                repair_gaps(bc, sym, tf)
                issues = check_quality(sym, tf)
                print(sym, tf, "OK" if not issues else json.dumps(issues)[:500])
    elif c == "backfill-derivs":
        from .data.collector import backfill_derivatives
        db.migrate()
        print(backfill_derivatives(s, args.days))
    elif c == "collect":
        from .data.collector import Collector
        db.migrate()
        asyncio.run(Collector(s).run())
    elif c in ("compare", "backtest", "research", "regimes", "walkforward"):
        from .research import compare, load_features, regime_report, research_pack, walk_forward
        feats, raw, funding = load_features(s)
        if c == "compare":
            print(compare(s, feats, raw, funding)["markdown"])
        elif c == "backtest":
            print(compare(s.model_copy(update={"strategies": [args.strategy]}), feats, raw, funding)["markdown"])
        elif c == "research":
            print(research_pack(s, feats, raw, funding, walkforward=not args.no_walkforward))
        elif c == "regimes":
            print(json.dumps(regime_report(feats), indent=2, default=str))
        else:
            print(json.dumps(walk_forward(s, feats, funding, args.strategy, args.train_days, args.test_days),
                             indent=2, default=str))
    elif c == "paper":
        from .paper import PaperTrader
        if s.mode != "paper":
            sys.exit("TB_MODE is not 'paper'")
        PaperTrader(s).run_forever()
    elif c == "testnet":
        from .paper import make_testnet_trader
        make_testnet_trader(s).run_forever()
    elif c == "status":
        with db.connect() as conn:
            print(json.dumps({
                "health": health(conn, s), "heartbeat": db.get_state(conn, "heartbeat"),
                "trading_enabled": db.get_state(conn, "trading_enabled"),
                "risk_state": db.get_state(conn, f"risk_state:{s.mode}") or db.get_state(conn, "risk_state"),
                "open_positions": conn.execute("SELECT venue, symbol, side, qty, entry_price, stop_price, target_price,"
                                               " entry_time FROM paper_positions WHERE status='OPEN'").fetchall(),
            }, indent=2, default=str))
    elif c == "health":
        try:
            with db.connect() as conn:
                h = health(conn, s, venue=args.venue)
        except Exception as e:
            h = {"ok": False, "problems": [f"database: {e}"]}
        print(json.dumps(h))
        return 0 if h["ok"] else 1
    elif c == "watchdog":
        from .reports import daily_summary
        al = Alerter(s, dedupe_s=1800)
        last_day = None
        while True:
            try:
                with db.connect() as conn:
                    h = health(conn, s)
                if not h["ok"] or h["problems"]:
                    al.send("critical" if not h["ok"] else "warning", "; ".join(h["problems"]), key="watchdog")
                today = datetime.now(timezone.utc).date()
                if last_day and today != last_day:
                    al.send("info", daily_summary(s, s.mode), key=f"daily-{today}")
                last_day = today
            except Exception as e:
                al.send("critical", f"watchdog cannot read the database: {e}", key="watchdog-db")
            time.sleep(60)
    elif c == "kill":
        state(trading_enabled=False, **({"flatten_request": True} if args.flatten else {}))
    elif c == "resume":
        state(trading_enabled=True)
    elif c == "flatten":
        state(flatten_request=True)
    elif c == "close":
        with db.connect() as conn:
            cur = set(db.get_state(conn, "close_request", []) or [])
        state(close_request=sorted(cur | {args.symbol.upper()}))
    elif c == "cancel-orders":
        state(cancel_orders_request=True)
    elif c == "emergency":
        state(emergency_shutdown=True)
    elif c in ("pause", "unpause"):
        with db.connect() as conn:
            cur = set(db.get_state(conn, "paused_strategies", []) or [])
        cur = cur | {args.strategy} if c == "pause" else cur - {args.strategy}
        state(paused_strategies=sorted(cur))
    elif c == "switch-to-paper":
        state(switch_to_paper=True)
    elif c == "reset-risk":
        state(risk_reset_request=True)
    elif c == "paper-report":
        from .reports import paper_vs_backtest
        print(json.dumps(paper_vs_backtest(s, args.venue), indent=2, default=str))
    elif c == "exec-report":
        from .reports import execution_quality
        print(json.dumps(execution_quality(), indent=2, default=str))
    elif c == "acceptance":
        from .reports import acceptance
        print(acceptance(s))
    elif c in ("ml-train", "ml-report"):
        from . import ml
        from .research import load_features
        feats, _, funding = load_features(s)
        if c == "ml-train":
            print(json.dumps(ml.train_and_register(s, feats, funding, args.strategy, args.model), indent=2, default=str))
        else:
            d = ml.build_dataset(s, feats, funding, args.strategy)
            print(ml.report_markdown(args.strategy, ml.evaluate(d), ml.importance(d) if len(d) >= 100 else None))
    elif c in ("ml-approve", "ml-retire"):
        with db.connect() as conn:
            if c == "ml-approve":
                n = conn.execute("UPDATE ml_models SET status='approved', approved_by=%s, approved_at=now()"
                                 " WHERE name=%s AND version=%s AND status='candidate'",
                                 (args.by, args.name, args.version)).rowcount
            else:
                n = conn.execute("UPDATE ml_models SET status='retired' WHERE name=%s AND version=%s",
                                 (args.name, args.version)).rowcount
            audit(conn, "cli", c, {"name": args.name, "version": args.version})
        print("updated" if n else "no matching model (approve needs a 'candidate')")
    elif c == "ml-drift":
        import joblib
        import pandas as pd
        from .ml import psi
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM ml_models WHERE name=%s AND version=%s",
                               (args.name, args.version)).fetchone()
            sigs = conn.execute("SELECT features FROM signals WHERE strategy=%s ORDER BY id DESC LIMIT 500",
                                (row["strategy"],)).fetchall()
        train = joblib.load(row["artifact_path"])["train_stats"]
        live = pd.DataFrame([r["features"] for r in sigs])
        out = {col: psi(pd.Series(v), live[col]) for col, v in train.items() if col in live}
        print(json.dumps({k: (round(v, 3) if v is not None else None) for k, v in out.items()}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
