"""The trading loop, shared by paper trading and Binance testnet execution.

Every cycle (default 15 s):
1. read operator controls (kill switch, flatten, close one position, pause strategy, risk reset,
   cancel pending orders, emergency shutdown, switch to paper);
2. fetch market data (1m candles + last price every cycle; full 15m/1h history only when a new
   15m candle has closed, which keeps bandwidth around 100 MB/day);
3. manage open positions through the broker (stops, targets, cutoff, time exit, funding);
4. on a freshly closed 15m candle: features -> regime -> strategy -> risk engine -> broker;
5. persist risk state, heartbeat and an equity snapshot; send alerts.

Startup follows spec 17.3: load config, verify DB, connect to the exchange, reconcile positions and
orders, verify protective orders, and only then allow new entries.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import db
from .config import Settings, get_settings
from .data.binance import TF_MS, BinanceClient, only_closed
from .engine import Position, funding_payment
from .execution.brokers import Broker, SimBroker
from .features import build
from .ops import Alerter
from .risk import DEFAULT_FILTERS, OpenExposure, RiskEngine, RiskState, SymbolFilters
from .strategies import get_strategy, prepare

log = logging.getLogger("trader")
FUNDING_HOURS = (0, 8, 16)


def _df(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    return df.set_index("open_time").sort_index()


class Trader:
    def __init__(self, s: Settings | None = None, client: BinanceClient | None = None,
                 broker: Broker | None = None, alerter: Alerter | None = None):
        self.s = s or get_settings()
        self.client = client or BinanceClient(self.s.binance_base_url)
        self.broker = broker or SimBroker(self.s)
        self.venue = self.broker.venue
        self.alerter = alerter or Alerter(self.s)
        self.strategy = get_strategy(self.s.active_strategy)
        self.filters: dict[str, SymbolFilters] = {}
        self.positions: dict[str, Position] = {}
        self.risk: RiskEngine | None = None
        self.last_bar: dict[str, str] = {}
        self.last_prices: dict[str, float] = {}
        self.last_snapshot: datetime | None = None
        self.bar = pd.Timedelta(milliseconds=TF_MS[self.s.signal_tf])
        self.history: dict[str, dict] = {}       # cached 15m/1h frames per symbol
        self.reconciliation = "not run"
        self.last_execution: str | None = None
        self.ml_filter = None

    # ------------------------------------------------------------------ alerts
    def alert(self, level: str, text: str, key: str | None = None) -> None:
        log.log(logging.WARNING if level != "info" else logging.INFO, "ALERT %s: %s", level, text)
        self.alerter.send(level, text, key)
        try:
            with db.connect() as conn:
                db.log_risk_event(conn, f"alert_{level}", {"text": text})
        except Exception:
            pass

    # ------------------------------------------------------------------ startup
    def startup(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        db.migrate()                                              # 1-2: config loaded, DB verified
        for sym in self.s.symbols:                                # 3: exchange reachable, filters
            try:
                fi = self.client.exchange_info(sym)
                self.filters[sym] = SymbolFilters(fi["step_size"], fi["min_qty"], fi["min_notional"], fi["tick_size"])
                with db.connect() as conn:
                    conn.execute(
                        "INSERT INTO symbols (symbol, tick_size, step_size, min_qty, min_notional)"
                        " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (symbol) DO UPDATE SET tick_size=EXCLUDED.tick_size,"
                        " step_size=EXCLUDED.step_size, min_qty=EXCLUDED.min_qty,"
                        " min_notional=EXCLUDED.min_notional, updated_at=now()",
                        (sym, fi["tick_size"], fi["step_size"], fi["min_qty"], fi["min_notional"]))
            except Exception as e:
                log.warning("exchangeInfo failed for %s (%s); using fallback filters", sym, e)
                self.filters[sym] = DEFAULT_FILTERS.get(sym, SymbolFilters())

        with db.connect() as conn:
            saved = db.get_state(conn, f"risk_state:{self.venue}") or (
                db.get_state(conn, "risk_state") if self.venue == "paper" else None)
            realized = conn.execute(
                "SELECT coalesce(sum(net_pnl),0) AS p FROM paper_positions WHERE status='CLOSED' AND venue=%s",
                (self.venue,)).fetchone()["p"]
            truth_equity = self.s.starting_equity + float(realized)
            state = None
            if saved:
                saved.pop("events", None)
                state = RiskState(**saved)
                if abs(state.equity - truth_equity) > 1e-6:
                    db.log_risk_event(conn, "equity_reconciled", {"saved": state.equity, "from_trades": truth_equity})
                    state.equity = truth_equity
            self.risk = RiskEngine(self.s, state, now=now)
            if state is None:
                st = self.risk.state
                st.equity = st.day_start_equity = st.week_start_equity = truth_equity
                st.high_water_mark = max(truth_equity, self.s.starting_equity)
            for r in conn.execute("SELECT * FROM paper_positions WHERE status='OPEN' AND venue=%s",
                                  (self.venue,)).fetchall():
                self.positions[r["symbol"]] = Position(
                    r["symbol"], r["side"], r["strategy"], float(r["qty"]), float(r["entry_price"]),
                    float(r["stop_price"]), float(r["target_price"]) if r["target_price"] is not None else None,
                    r["entry_time"], float(r["entry_fee"]), get_strategy(r["strategy"]).max_hold_bars
                    if r["strategy"] in _registry() else self.strategy.max_hold_bars,
                    funding=float(r["funding"]), id=r["id"])
            self.last_bar = db.get_state(conn, f"last_bar:{self.venue}") or (
                db.get_state(conn, "last_bar", {}) if self.venue == "paper" else {}) or {}
            if db.get_state(conn, "trading_enabled") is None:
                db.set_state(conn, "trading_enabled", True)

        self._load_ml_filter()
        self.reconciliation = self.broker.setup(self, now)        # 4-7: positions, orders, protection
        with db.connect() as conn:
            db.log_risk_event(conn, "startup", {"venue": self.venue, "open_positions": list(self.positions),
                                                "equity": self.risk.state.equity, "reconciliation": self.reconciliation,
                                                "strategy": f"{self.strategy.name} v{self.strategy.version}"})
        level = "info" if self.reconciliation == "ok" else "critical"
        self.alert(level, f"started ({self.venue}, {self.strategy.name} v{self.strategy.version}); "
                          f"reconciliation: {self.reconciliation}; open: {list(self.positions) or 'none'}")

    def _load_ml_filter(self) -> None:
        if not self.s.ml_filter_model:
            return
        name, _, version = self.s.ml_filter_model.partition(":")
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM ml_models WHERE name=%s AND version=%s", (name, version)).fetchone()
        if not row or row["status"] != "approved":
            self.alert("critical", f"ML filter {self.s.ml_filter_model} is not an APPROVED model; running without it")
            return
        if row["strategy"] != self.strategy.name:
            self.alert("critical", f"ML filter was trained for {row['strategy']}, not {self.strategy.name}; not used")
            return
        from .ml import MLFilter
        self.ml_filter = MLFilter(row["artifact_path"], self.s.ml_threshold)
        log.info("ML filter %s loaded (threshold %.2f)", self.s.ml_filter_model, self.s.ml_threshold)

    # ------------------------------------------------------------------ one cycle
    def step(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        self.risk.roll(now)
        with db.connect() as conn:
            ctl = {k: db.get_state(conn, k) for k in (
                "trading_enabled", "flatten_request", "risk_reset_request", "close_request",
                "cancel_orders_request", "emergency_shutdown", "switch_to_paper", "paused_strategies")}
            enabled = ctl["trading_enabled"] is not False
            if ctl["risk_reset_request"]:
                self.risk.manual_reset()
                db.set_state(conn, "risk_reset_request", False)
            if ctl["emergency_shutdown"]:
                self.risk.halt("emergency_shutdown")
                db.set_state(conn, "trading_enabled", False)
                db.set_state(conn, "emergency_shutdown", False)
                enabled = False
                ctl["flatten_request"] = True
                self.alert("critical", "EMERGENCY SHUTDOWN: closing all positions, entries disabled")
            if ctl["switch_to_paper"] and self.venue != "paper":
                db.set_state(conn, "trading_enabled", False)
                db.set_state(conn, "switch_to_paper", False)
                enabled = False
                ctl["flatten_request"] = True
                self.alert("critical", "switch to paper requested: positions closed, entries off. "
                                       "Restart with TB_MODE=paper to continue in paper mode.")
            paused = set(ctl["paused_strategies"] or []) | set(self.s.paused_strategies)
            close_syms = set(ctl["close_request"] or [])
            if ctl["cancel_orders_request"]:
                n = self.broker.cancel_pending(self)
                db.set_state(conn, "cancel_orders_request", False)
                db.log_risk_event(conn, "cancel_pending_orders", {"symbols": n})

            market: dict[str, dict] = {}
            for sym in self.s.symbols:
                try:
                    market[sym] = self._fetch(conn, sym, now)
                except Exception as e:
                    log.error("market data failed for %s: %s", sym, e)
                    db.log_risk_event(conn, "data_error", {"symbol": sym, "error": str(e)[:300]})
            conn.commit()

            # --- manage open positions first
            for sym, p in list(self.positions.items()):
                m = market.get(sym)
                if m is None:
                    continue
                try:
                    if ctl["flatten_request"] or sym in close_syms:
                        self._exit(p, m["price"], now, "manual_close" if sym in close_syms else "manual_flatten")
                        continue
                    if self.risk.past_cutoff(now):
                        self._exit(p, m["price"], now, "daily_cutoff")
                        continue
                    res = self.broker.check(self, p, m, now)
                    if res:
                        self._finalize(p, res, now)
                        continue
                    self._apply_funding(p, now, m["price"])
                    held = (pd.Timestamp(now) - pd.Timestamp(p.entry_time)) / self.bar
                    if held >= p.max_hold_bars:
                        self._exit(p, m["price"], now, "time_exit")
                except Exception as e:
                    log.exception("managing %s failed", sym)
                    self.alert("critical", f"{sym}: position management error: {e}", key=f"manage-{sym}")
            if ctl["flatten_request"]:
                db.set_state(conn, "flatten_request", False)
            if close_syms:
                db.set_state(conn, "close_request", [])

            # --- new signals on freshly closed candles
            entries_ok = (enabled and len(market) == len(self.s.symbols) and self.reconciliation == "ok"
                          and self.strategy.name not in paused)
            for sym, m in market.items():
                if m.get("ltf") is None:
                    continue
                last_ot = m["ltf"].index[-1]
                key = last_ot.isoformat()
                if self.last_bar.get(sym) == key:
                    continue
                self.last_bar[sym] = key
                age_since_close = pd.Timestamp(now) - (last_ot + self.bar)
                if age_since_close > pd.Timedelta(seconds=self.s.signal_expiry_bars * self.bar.total_seconds() / 4):
                    continue  # closed long ago (restart): a late signal would be stale
                why = None if entries_ok else (
                    "reconciliation not ok: " + self.reconciliation if self.reconciliation != "ok" else
                    "strategy paused" if self.strategy.name in paused else
                    "new entries disabled (kill switch or missing market data)")
                self._on_bar(conn, sym, m, now, why)
            db.set_state(conn, f"last_bar:{self.venue}", self.last_bar)
            self._persist(conn, now, market)

    # ------------------------------------------------------------------ market data
    def _fetch(self, conn, sym: str, now: datetime) -> dict:
        m1_rows = only_closed(self.client.klines(sym, self.s.monitor_tf, limit=30), now)
        db.upsert_ohlcv(conn, sym, self.s.monitor_tf, m1_rows[-5:])
        price = float(self.client.last_price(sym))
        self.last_prices[sym] = price
        age = (now - m1_rows[-1]["close_time"]).total_seconds() if m1_rows else 1e9

        # Full history only when a new 15m candle should exist (bandwidth: ~100 MB/day, not GBs).
        expected_last = pd.Timestamp(now).floor(self.bar) - self.bar
        cached = self.history.get(sym)
        if cached is None or cached["ltf"].index[-1] < expected_last:
            ltf_rows = only_closed(self.client.klines(sym, self.s.signal_tf, limit=1000), now)
            htf_rows = only_closed(self.client.klines(sym, self.s.confirm_tf, limit=500), now)
            db.upsert_ohlcv(conn, sym, self.s.signal_tf, ltf_rows[-5:])
            db.upsert_ohlcv(conn, sym, self.s.confirm_tf, htf_rows[-3:])
            if ltf_rows and htf_rows:
                cached = {"ltf": _df(ltf_rows), "htf": _df(htf_rows)}
                self.history[sym] = cached

        def m1_since(p: Position):
            return [c for c in m1_rows if c["open_time"] >= p.entry_time]

        return {"ltf": cached["ltf"] if cached else None, "htf": cached["htf"] if cached else None,
                "price": price, "age": age, "m1_since": m1_since}

    # ------------------------------------------------------------------ signals -> orders
    def _on_bar(self, conn, sym: str, m: dict, now: datetime, blocked_reason: str | None) -> None:
        feats = prepare(build(m["ltf"], m["htf"], self.s.signal_tf, self.s.confirm_tf,
                              self._derivatives(conn, sym, m["ltf"].index)))
        others = [h["ltf"]["close"].pct_change(10) for o, h in self.history.items() if o != sym]
        if others:   # relative strength vs the other traded symbols, same as research
            feats["rel_strength"] = feats["roc10"] - pd.concat(others, axis=1).mean(axis=1).reindex(feats.index)
        row = feats.iloc[-1].to_dict()
        bar_time = feats.index[-1]
        sig = self.strategy.generate(row)
        db.set_state(conn, f"regime:{sym}", {"bar": bar_time.isoformat(), "regime": _regime_label(row)})
        if sig is None:
            return
        key = f"{self.venue}|{self.strategy.name}|{sym}|{bar_time.isoformat()}"
        decision, reason, qty = "REJECTED", blocked_reason, 0.0
        if blocked_reason is None and self.ml_filter is not None:
            ok, prob = self.ml_filter.allow(row, sig.direction)
            if not ok:
                blocked_reason = reason = f"ml filter: p(win)={prob:.2f} < {self.s.ml_threshold:.2f}"
        if blocked_reason is None:
            if sym in self.positions:
                reason = "position already open on symbol"
            else:
                exposure = [OpenExposure(p.symbol, p.side, p.notional(self.last_prices.get(p.symbol)))
                            for p in self.positions.values()]
                unreal = sum(p.unrealized(self.last_prices[p.symbol]) for p in self.positions.values()
                             if p.symbol in self.last_prices)
                d = self.risk.evaluate(symbol=sym, direction=sig.direction, entry=m["price"], stop=sig.stop,
                                       now=now, open_exposure=exposure, data_age_s=m["age"],
                                       unrealized=unreal, filters=self.filters.get(sym))
                decision, reason, qty = ("APPROVED", None, d.qty) if d.approved else ("REJECTED", d.reason, 0.0)
        row_id = conn.execute(
            "INSERT INTO signals (idempotency_key, symbol, strategy, strategy_ver, direction, bar_time, regime,"
            " stop_price, target_price, features, decision, reject_reason)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
            (key, sym, sig.strategy, sig.version, "BUY" if sig.direction == "LONG" else "SELL", bar_time,
             sig.regime, sig.stop, sig.target, json.dumps(sig.features), decision, reason),
        ).fetchone()
        conn.commit()  # the signal is recorded before any order is sent
        if row_id is None:
            log.info("duplicate signal %s ignored", key)
            return
        log.info("signal %s %s %s -> %s %s", sym, sig.strategy, sig.direction, decision, reason or "")
        if decision != "APPROVED":
            return
        self._enter(conn, sym, sig, qty, m["price"], now, row_id["id"])

    def _enter(self, conn, sym, sig, qty: float, price: float, now: datetime, signal_id: int | None) -> Position | None:
        fill = self.broker.open(self, sym, sig, qty, price, now)
        if fill is None:
            db.log_risk_event(conn, "entry_not_filled", {"symbol": sym, "price": price, "stop": sig.stop})
            return None
        p = Position(sym, sig.direction, sig.strategy, fill["qty"], fill["entry_price"], sig.stop, sig.target, now,
                     fill["entry_fee"], self.strategy.max_hold_bars)
        p.id = conn.execute(
            "INSERT INTO paper_positions (signal_id, symbol, side, strategy, qty, entry_price, stop_price,"
            " target_price, entry_time, entry_fee, venue, expected_entry)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (signal_id, sym, p.side, p.strategy, p.qty, p.entry_price, p.stop, p.target, now, p.entry_fee,
             self.venue, fill.get("expected")),
        ).fetchone()["id"]
        conn.commit()
        self.positions[sym] = p
        if fill.get("order") is not None:
            self.broker.book.annotate(fill["order"], position_id=p.id)
        self.last_execution = now.isoformat()
        if not self.broker.protect(self, p):
            self.alert("critical", f"{sym}: protective stop could not be placed, closing immediately")
            self._exit(p, price, now, "protection_failed")
            return None
        self.alert("info", f"OPEN {sym} {p.side} qty={p.qty} @ {p.entry_price:.4f} stop={p.stop:.4f} "
                           f"target={p.target if p.target is None else round(p.target, 4)}")
        return p

    def _derivatives(self, conn, sym: str, index) -> pd.DataFrame | None:
        """Funding, OI, order flow, book and liquidation features from the collector's tables
        (last 3 days only). Missing data simply leaves those features empty."""
        from .features import derivatives_features
        try:
            d = db.load_derivatives(conn, sym, start=index[-1] - pd.Timedelta(days=3))
            return derivatives_features(index, self.s.signal_tf, d["funding"], d["oi"], d["orderflow"],
                                        d["book"], d["liq"])
        except Exception as e:
            log.warning("derivatives features unavailable for %s: %s", sym, e)
            return None

    def _exit(self, p: Position, price: float, now: datetime, reason: str) -> None:
        res = self.broker.close(self, p, price, now, reason)
        self._finalize(p, res, now)

    def _finalize(self, p: Position, res: dict, now: datetime) -> None:
        exit_px, exit_fee, reason = res["exit_price"], res["exit_fee"], res["reason"]
        gross = p.sign * (exit_px - p.entry_price) * p.qty
        net = gross - p.entry_fee - exit_fee + p.funding
        with db.connect() as conn:
            conn.execute(
                "UPDATE paper_positions SET status='CLOSED', exit_price=%s, exit_time=%s, exit_fee=%s, funding=%s,"
                " net_pnl=%s, exit_reason=%s WHERE id=%s AND status='OPEN'",
                (exit_px, now, exit_fee, p.funding, net, reason, p.id))
            before = len(self.risk.state.events)
            self.risk.on_trade_closed(net, now)
            for ev in self.risk.state.events[before:]:
                self.alert("critical", f"risk limit hit: {ev['kind']}", key=f"risk-{ev['kind']}-{now.date()}")
        self.positions.pop(p.symbol, None)
        self.last_execution = now.isoformat()
        self.alert("info", f"CLOSE {p.symbol} {p.side} @ {exit_px:.4f} net={net:+.2f} ({reason})")

    def update_position_qty(self, p: Position) -> None:
        with db.connect() as conn:
            conn.execute("UPDATE paper_positions SET qty=%s WHERE id=%s", (p.qty, p.id))

    def _apply_funding(self, p: Position, now: datetime, price: float) -> None:
        last = pd.Timestamp(p.meta.get("funding_checked", p.entry_time))
        for d in (now - timedelta(days=1), now):
            for h in FUNDING_HOURS:
                ft = pd.Timestamp(d.replace(hour=h, minute=0, second=0, microsecond=0))
                if last < ft <= pd.Timestamp(now) and ft > pd.Timestamp(p.entry_time):
                    try:
                        rates = self.client.funding_rates(p.symbol, start_ms=int(ft.timestamp() * 1000) - 60_000,
                                                          end_ms=int(ft.timestamp() * 1000) + 60_000)
                        if rates:
                            p.funding += funding_payment(p, price, rates[-1]["funding_rate"])
                            with db.connect() as conn:
                                conn.execute("UPDATE paper_positions SET funding=%s WHERE id=%s", (p.funding, p.id))
                    except Exception as e:
                        log.warning("funding fetch failed: %s", e)
                        return
        p.meta["funding_checked"] = pd.Timestamp(now)

    # ------------------------------------------------------------------ persistence
    def _persist(self, conn, now: datetime, market: dict) -> None:
        for ev in self.risk.state.events:
            db.log_risk_event(conn, ev["kind"], ev)
        self.risk.state.events.clear()
        db.set_state(conn, f"risk_state:{self.venue}", self.risk.state.to_dict())
        if self.venue == "paper":
            db.set_state(conn, "risk_state", self.risk.state.to_dict())   # backwards compatible key
        unreal = sum(p.unrealized(self.last_prices.get(p.symbol, p.entry_price)) + p.funding
                     for p in self.positions.values())
        hb = {
            "ts": now.isoformat(), "venue": self.venue, "symbols_ok": list(market), "strategy": self.strategy.name,
            "strategy_version": self.strategy.version,
            "data_age_s": {k: round(v["age"], 1) for k, v in market.items()},
            "prices": self.last_prices, "halted": self.risk.state.halted, "halt_reason": self.risk.state.halt_reason,
            "disabled_today": self.risk.state.disabled_until_next_day, "reconciliation": self.reconciliation,
            "last_candle": self.last_bar, "last_execution": self.last_execution, "broker": self.broker.info()
            if now.second < self.s.poll_seconds or self.venue == "paper" else (
                db.get_state(conn, f"heartbeat:{self.venue}") or {}).get("broker"),
        }
        db.set_state(conn, f"heartbeat:{self.venue}", hb)
        db.set_state(conn, "heartbeat", hb)
        if self.last_snapshot is None or now - self.last_snapshot >= timedelta(minutes=1):
            conn.execute(
                "INSERT INTO account_snapshots (venue, ts, equity, realized_pnl, unrealized_pnl, high_water_mark,"
                " trading_enabled) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (venue, ts) DO NOTHING",
                (self.venue, now, self.risk.state.equity + unreal, self.risk.state.equity - self.s.starting_equity, unreal,
                 self.risk.state.high_water_mark,
                 not (self.risk.state.halted or self.risk.state.disabled_until_next_day)))
            self.last_snapshot = now

    # ------------------------------------------------------------------ loop
    def run_forever(self) -> None:
        self.startup()
        errors = 0
        while True:
            t0 = time.time()
            try:
                self.step()
                if errors >= 3:
                    self.alert("info", "trader recovered after errors")
                errors = 0
            except Exception as e:
                errors += 1
                log.exception("cycle failed (%d in a row): %s", errors, e)
                if errors in (3, 20):
                    self.alert("critical", f"trader cycle failing repeatedly ({errors}x): {e}", key="cycle-fail")
                if errors >= 5:
                    time.sleep(60)
                if self.reconciliation != "ok" and errors % 10 == 0:
                    self.reconciliation = self.broker.setup(self, datetime.now(timezone.utc))
            time.sleep(max(1.0, self.s.poll_seconds - (time.time() - t0)))


def _registry():
    from .strategies import REGISTRY
    return REGISTRY


def _regime_label(row: dict) -> str:
    from .regime import classify
    try:
        return classify(row).label
    except Exception:
        return "unknown"
