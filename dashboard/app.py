"""Streamlit monitoring dashboard (spec Part XVI). Password-protected (TB_DASHBOARD_PASSWORD),
served on localhost only; reach it from another machine through an SSH tunnel.
Every control writes an audit_log row. Nothing here can enable real-money trading."""
from __future__ import annotations

import hmac
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradebot import db  # noqa: E402
from tradebot.config import get_settings  # noqa: E402
from tradebot.ops import audit, health  # noqa: E402

st.set_page_config(page_title="Tradebot", layout="wide")

pw = os.environ.get("TB_DASHBOARD_PASSWORD", "")
if not pw:
    st.error("Set TB_DASHBOARD_PASSWORD in .env to use the dashboard.")
    st.stop()
if st.session_state.get("auth") is not True:
    entered = st.text_input("Password", type="password")
    if entered and hmac.compare_digest(entered, pw):
        st.session_state["auth"] = True
        st.rerun()
    elif entered:
        st.error("Wrong password")
    st.stop()

s = get_settings()
venue = st.sidebar.radio("Venue", ["paper", "testnet"], index=0 if s.mode == "paper" else 1)
st.sidebar.caption("Paper = simulated fills. Testnet = Binance test funds. There is no live mode.")


def q(sql: str, args=()):
    with db.connect() as conn:
        return pd.DataFrame(conn.execute(sql, args).fetchall())


def control(label: str, key: str, value, help_: str | None = None, kind: str = "secondary"):
    if st.button(label, help=help_, type=kind, key=f"btn-{label}"):
        with db.connect() as conn:
            db.set_state(conn, key, value)
            audit(conn, "dashboard", key, {"value": value})
        st.success(f"{label}: sent. The bot applies it within one cycle (~15 s).")


with db.connect() as conn:
    hb = db.get_state(conn, f"heartbeat:{venue}") or (db.get_state(conn, "heartbeat") if venue == "paper" else None) or {}
    rs = db.get_state(conn, f"risk_state:{venue}") or (db.get_state(conn, "risk_state") if venue == "paper" else None) or {}
    enabled = db.get_state(conn, "trading_enabled", True)
    paused = db.get_state(conn, "paused_strategies", []) or []
    h = health(conn, s, venue=venue)
    col = db.get_state(conn, "collector_heartbeat") or {}
    regimes = {sym: db.get_state(conn, f"regime:{sym}") for sym in s.symbols}

st.title(f"Tradebot · {venue.upper()}")
if not h["ok"] or h["problems"]:
    st.error("Health: " + "; ".join(h["problems"]))

# ------------------------------------------------------------------ 16.1 account
st.subheader("Account")
snap = q("SELECT * FROM account_snapshots WHERE venue=%s ORDER BY ts", (venue,))
closed = q("SELECT * FROM paper_positions WHERE status='CLOSED' AND venue=%s ORDER BY exit_time", (venue,))
eq_now = float(snap.equity.iloc[-1]) if len(snap) else s.starting_equity
unreal = float(snap.unrealized_pnl.iloc[-1]) if len(snap) else 0.0
hwm = float(rs.get("high_water_mark", s.starting_equity))
now = datetime.now(timezone.utc)


def pnl_since(days: float) -> float:
    if closed.empty:
        return 0.0
    t = pd.to_datetime(closed.exit_time, utc=True)
    return float(closed.net_pnl.astype(float)[t >= now - timedelta(days=days)].sum())


bal = (hb.get("broker") or {}).get("exchange_balance_usdt")
c = st.columns(5)
c[0].metric("Initial capital", f"${s.starting_equity:,.2f}")
c[1].metric("Equity (incl. open)", f"${eq_now:,.2f}", f"{eq_now - s.starting_equity:+,.2f}")
c[2].metric("Available balance", f"${bal:,.2f}" if bal is not None else "– (paper)")
c[3].metric("Realized / unrealized", f"{float(closed.net_pnl.astype(float).sum()) if len(closed) else 0:+,.2f}",
            f"{unreal:+,.2f} open")
c[4].metric("Drawdown from HWM", f"{100 * (eq_now / hwm - 1):.2f}%")
c = st.columns(3)
c[0].metric("Daily PnL", f"{pnl_since(1):+,.2f}")
c[1].metric("Weekly PnL", f"{pnl_since(7):+,.2f}")
c[2].metric("Monthly PnL", f"{pnl_since(30):+,.2f}")
if len(snap):
    st.line_chart(snap.set_index("ts")[["equity"]].astype(float))

# ------------------------------------------------------------------ 16.2 trading
st.subheader("Open positions")
op = q("SELECT id, symbol, side, strategy, qty, entry_price, stop_price, target_price, entry_time, funding"
       " FROM paper_positions WHERE status='OPEN' AND venue=%s", (venue,))
if len(op):
    prices = hb.get("prices", {})
    op["current_price"] = op.symbol.map(prices)
    sign = op.side.map({"LONG": 1, "SHORT": -1})
    op["unrealized"] = sign * (op.current_price - op.entry_price.astype(float)) * op.qty.astype(float)
    op["current_risk"] = (op.entry_price.astype(float) - op.stop_price.astype(float)).abs() * op.qty.astype(float)
    st.dataframe(op, use_container_width=True)
else:
    st.write("None")

# ------------------------------------------------------------------ 16.3 strategy analytics
st.subheader("Strategy")
c = st.columns(4)
c[0].metric("Active strategy", f"{hb.get('strategy', s.active_strategy)} v{hb.get('strategy_version', '?')}")
c[1].metric("Paused", ", ".join(paused) or "none")
c[2].metric("Regime", " · ".join(f"{k.replace('USDT', '')}: {(v or {}).get('regime', '?')}" for k, v in regimes.items()))
trades_7d = len(closed[pd.to_datetime(closed.exit_time, utc=True) >= now - timedelta(days=7)]) if len(closed) else 0
c[3].metric("Trades / day (7d)", f"{trades_7d / 7:.1f}")
if len(closed):
    perf = closed.assign(win=closed.net_pnl.astype(float) > 0).groupby("strategy").agg(
        trades=("id", "count"), net=("net_pnl", lambda x: float(x.astype(float).sum())), win_rate=("win", "mean"))
    st.dataframe(perf, use_container_width=True)
sig = q("SELECT created_at, symbol, strategy, strategy_ver, direction, regime, decision, reject_reason"
        " FROM signals WHERE idempotency_key LIKE %s OR idempotency_key NOT LIKE '%%|%%|%%|%%'"
        " ORDER BY id DESC LIMIT 100", (f"{venue}|%",))
if len(sig):
    approved = float((sig.decision == "APPROVED").mean() * 100)
    st.caption(f"Signal quality: {approved:.0f}% of the last {len(sig)} signals approved by the risk engine")
    t1, t2 = st.tabs(["Latest signals", "Rejected signals"])
    t1.dataframe(sig, use_container_width=True)
    t2.dataframe(sig[sig.decision == "REJECTED"], use_container_width=True)

st.subheader("Closed trades")
if len(closed):
    st.dataframe(closed[["symbol", "side", "strategy", "entry_time", "exit_time", "entry_price", "exit_price",
                         "qty", "net_pnl", "exit_reason"]].iloc[::-1], use_container_width=True)

# ------------------------------------------------------------------ 16.4 system health
st.subheader("System health")
hb_age = h.get("heartbeat_age_s")
pend = q("SELECT client_order_id, purpose, symbol, side, type, status, created_at FROM orders WHERE venue=%s AND"
         " status IN ('SUBMITTED','ACKNOWLEDGED','PARTIALLY_FILLED','UNKNOWN') ORDER BY id DESC", (venue,))
c = st.columns(4)
c[0].metric("Exchange connection", "OK" if hb.get("symbols_ok") and len(hb["symbols_ok"]) == len(s.symbols) else "PROBLEM")
c[1].metric("Bot heartbeat", f"{hb_age:.0f}s ago" if hb_age is not None else "never")
ws_age = col.get("stream_age_s") or {}
c[2].metric("WebSocket streams", f"{len(ws_age)} live · max age {max(ws_age.values()):.0f}s" if ws_age else "collector off")
c[3].metric("Reconciliation", hb.get("reconciliation", "–"))
c = st.columns(4)
c[0].metric("Data freshness", ", ".join(f"{k.replace('USDT', '')} {v:.0f}s" for k, v in (hb.get("data_age_s") or {}).items()) or "–")
c[1].metric("Last processed candle", max((hb.get("last_candle") or {"-": "–"}).values())[:16])
c[2].metric("Last execution", (hb.get("last_execution") or "–")[:19])
c[3].metric("Risk engine", "HALTED: " + rs.get("halt_reason", "") if rs.get("halted") else
            ("PAUSED TODAY" if rs.get("disabled_until_next_day") else "OK"))
st.caption("Database: OK (this page reads it) · Redis: not used in this build (PostgreSQL holds all state).")
if len(pend):
    st.write("Pending orders")
    st.dataframe(pend, use_container_width=True)
errs = q("SELECT created_at, kind, detail FROM risk_events WHERE kind LIKE 'alert_%%' OR kind LIKE '%%error%%'"
         " OR kind IN ('halt','max_drawdown','weekly_loss_limit','daily_loss_limit','consecutive_losses')"
         " ORDER BY id DESC LIMIT 50")
st.write("Errors and alerts")
st.dataframe(errs, use_container_width=True)

# ------------------------------------------------------------------ 16.5 controls
st.subheader("Controls")
st.caption(f"New entries are currently **{'ENABLED' if enabled else 'DISABLED'}**. Every action is audit-logged.")
c = st.columns(3)
with c[0]:
    control("Disable new entries", "trading_enabled", False, kind="primary")
    control("Enable new entries", "trading_enabled", True)
with c[1]:
    strat = st.selectbox("Strategy", s.strategies, index=s.strategies.index(s.active_strategy)
                         if s.active_strategy in s.strategies else 0)
    if st.button("Pause strategy"):
        with db.connect() as conn:
            db.set_state(conn, "paused_strategies", sorted(set(paused) | {strat}))
            audit(conn, "dashboard", "pause", {"strategy": strat})
        st.success(f"{strat} paused")
    if st.button("Unpause strategy"):
        with db.connect() as conn:
            db.set_state(conn, "paused_strategies", sorted(set(paused) - {strat}))
            audit(conn, "dashboard", "unpause", {"strategy": strat})
        st.success(f"{strat} unpaused")
with c[2]:
    if len(op):
        sym = st.selectbox("Position", sorted(op.symbol.unique()))
        control("Close this position", "close_request", [sym])
    control("Cancel pending orders", "cancel_orders_request", True)
    control("Reset risk halt", "risk_reset_request", True, "Only after you understand why it halted")
st.divider()
c = st.columns(3)
confirm = c[0].checkbox("I want to stop everything")
if confirm:
    control("EMERGENCY SHUTDOWN", "emergency_shutdown", True, "Halt, disable entries, close every position", "primary")
if venue == "testnet":
    confirm2 = c[1].checkbox("Switch to paper trading")
    if confirm2:
        control("Close testnet positions and stop", "switch_to_paper", True,
                "Then restart with TB_MODE=paper (docker compose up -d paper)")

st.subheader("Audit log")
st.dataframe(q("SELECT created_at, actor, action, detail FROM audit_log ORDER BY id DESC LIMIT 30"),
             use_container_width=True)
