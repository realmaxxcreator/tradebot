"""Event-driven backtester. Uses the SAME strategy, risk and position logic as the paper
trader; only the data source and the fill adapter differ.

Timing rules (no look-ahead):
- A signal is generated from a CLOSED candle t.
- Entry happens at the OPEN of candle t+1 (plus slippage and taker fee).
- Stops/targets are checked on later candles' high/low; stop wins ties.
- Flat at the daily cutoff; time-based exit after max_hold_bars.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from .config import Settings
from .engine import Position, check_exit_on_bar, close_pnl, fee, funding_payment, slip, trail_stop
from .data.binance import TF_MS
from .features import WARMUP_BARS
from .risk import OpenExposure, RiskEngine, RiskState, _week_key
from .strategies import Strategy, prepare


@dataclass
class BacktestResult:
    strategy: str
    version: str
    trades: pd.DataFrame
    equity_curve: pd.Series
    metrics: dict
    risk_events: list = field(default_factory=list)
    decisions: list = field(default_factory=list)   # every signal and what the risk engine said
    open_positions: list = field(default_factory=list)  # only with close_at_end=False (live paper)
    pending_entries: list = field(default_factory=list)
    risk_state: dict = field(default_factory=dict)


def dataset_hash(frames: dict[str, pd.DataFrame]) -> str:
    h = hashlib.sha256()
    for sym in sorted(frames):
        df = frames[sym]
        h.update(sym.encode())
        h.update(pd.util.hash_pandas_object(df[["open", "high", "low", "close"]], index=True).values.tobytes())
    return h.hexdigest()[:16]


def run_backtest(features: dict[str, pd.DataFrame], strategy: Strategy, s: Settings,
                 funding: dict[str, pd.Series] | None = None, start: datetime | None = None,
                 end: datetime | None = None, record_decisions: bool = False,
                 close_at_end: bool = True) -> BacktestResult:
    """features: symbol -> output of features.build(), indexed by candle open_time.
    close_at_end=False is the live-paper mode: positions still open at the last closed candle stay
    open (reported in open_positions, marked to the last close) instead of being closed as end_of_data."""
    funding = funding or {}
    feats = {sym: prepare(df) for sym, df in features.items()}
    bar = pd.Timedelta(milliseconds=TF_MS[s.signal_tf])

    all_times = sorted(set().union(*[df.index[WARMUP_BARS:] for df in feats.values()]))
    if start is not None:
        all_times = [t for t in all_times if t >= pd.Timestamp(start)]
    if end is not None:
        all_times = [t for t in all_times if t < pd.Timestamp(end)]
    if not all_times:
        raise ValueError("no data in range after warm-up")

    t0 = all_times[0].to_pydatetime()
    eq0 = s.starting_equity
    risk = RiskEngine(s, RiskState(eq0, eq0, t0.date().isoformat(), eq0, _week_key(t0), eq0))
    open_pos: dict[str, Position] = {}
    pending: dict[str, tuple] = {}
    trades: list[dict] = []
    decisions: list[dict] = []
    curve: dict = {}
    rows = {sym: df.to_dict("index") for sym, df in feats.items()}
    fund_iter = {sym: ser for sym, ser in funding.items()}

    last_exit: dict[str, pd.Timestamp] = {}
    cooldown = pd.Timedelta(milliseconds=TF_MS[s.signal_tf]) * int(getattr(strategy, "cooldown_bars", 0) or 0)

    def close(p: Position, raw: float, when: pd.Timestamp, reason: str):
        last_exit[p.symbol] = when
        r = close_pnl(p, raw, s)
        trades.append({
            "symbol": p.symbol, "side": p.side, "entry_time": p.entry_time, "exit_time": when,
            "entry_price": p.entry_price, "exit_price": r["exit_price"], "qty": p.qty,
            "gross_pnl": r["gross"], "fees": p.entry_fee + r["exit_fee"], "funding": p.funding,
            "net_pnl": r["net"], "exit_reason": reason, "bars_held": p.bars_held,
            "regime": p.meta.get("regime"),
        })
        risk.on_trade_closed(r["net"], when.to_pydatetime())
        del open_pos[p.symbol]

    for t in all_times:
        now_open = t.to_pydatetime()
        risk.roll(now_open)
        for sym in feats:
            row = rows[sym].get(t)
            if row is None:
                continue
            o, h, l, c = row["open"], row["high"], row["low"], row["close"]

            # 1) daily cutoff: flatten at the open of the first candle at/after cutoff
            # (a swing strategy with overnight=True keeps its position; it is an explicit owner decision)
            if sym in open_pos and risk.past_cutoff(now_open) and not getattr(strategy, "overnight", False):
                close(open_pos[sym], o, t, "daily_cutoff")
            if sym in pending and risk.past_cutoff(now_open):
                pending.pop(sym)

            # 2) fill pending entry at this candle's open
            if sym in pending:
                sig, qty = pending.pop(sym)
                stop_ok = (o > sig.stop) if sig.direction == "LONG" else (o < sig.stop)
                if not stop_ok and record_decisions:
                    decisions.append({"time": t, "symbol": sym, "event": "entry_skipped",
                                      "direction": sig.direction, "reason": "price opened beyond stop"})
                if stop_ok:
                    px = slip(o, sig.direction, True, s)
                    open_pos[sym] = Position(sym, sig.direction, sig.strategy, qty, px, sig.stop,
                                             sig.target, now_open, fee(px, qty, s), strategy.max_hold_bars,
                                             meta={"regime": sig.regime})

            # 3) exits inside this candle
            p = open_pos.get(sym)
            if p is not None:
                p.bars_held += 1
                hit = check_exit_on_bar(p, o, h, l)
                if hit:
                    reason = hit[0]
                    if reason == "stop" and "best" in p.meta:
                        reason = "trailing_stop"
                    close(p, hit[1], t + bar, reason)
                elif p.bars_held >= p.max_hold_bars:
                    close(p, c, t + bar, "time_exit")
                elif getattr(strategy, "trail_atr", None):
                    trail_stop(p, h, l, row.get("atr"), strategy.trail_atr)

            # 4) funding settled during this candle
            p = open_pos.get(sym)
            fs = fund_iter.get(sym)
            if p is not None and fs is not None and len(fs):
                hits = fs[(fs.index >= t) & (fs.index < t + bar)]
                for _, rate in hits.items():
                    p.funding += funding_payment(p, c, rate)

            # 5) new signal on the close of this candle -> pending for next open
            decided_at = (t + bar).to_pydatetime()
            if sym in open_pos or sym in pending:
                continue
            if cooldown and sym in last_exit and t + bar < last_exit[sym] + cooldown:
                continue   # spec 10.3: no re-entry during the cooldown after a trade
            sig = strategy.generate(row)
            if sig is None:
                continue
            exposure = [OpenExposure(x.symbol, x.side, x.notional()) for x in open_pos.values()]
            exposure += [OpenExposure(k, v[0].direction, v[1] * v[0].entry_ref) for k, v in pending.items()]
            unreal = sum(x.unrealized(rows[x.symbol][t]["close"]) for x in open_pos.values()
                         if rows[x.symbol].get(t) is not None)
            d = risk.evaluate(symbol=sym, direction=sig.direction, entry=sig.entry_ref, stop=sig.stop,
                              now=decided_at, open_exposure=exposure, unrealized=unreal)
            if record_decisions:
                decisions.append({"time": t + bar, "symbol": sym, "event": "signal", "strategy": sig.strategy,
                                  "direction": sig.direction, "regime": sig.regime, "why": sig.reason,
                                  "entry_ref": sig.entry_ref, "stop": sig.stop, "target": sig.target,
                                  "approved": d.approved, "reason": d.reason, "qty": d.qty})
            if d.approved:
                pending[sym] = (sig, d.qty)

        mtm = sum(x.unrealized(rows[x.symbol][t]["close"]) + x.funding for x in open_pos.values()
                  if rows[x.symbol].get(t) is not None)
        curve[t + bar] = risk.state.equity + mtm

    last_t = all_times[-1]
    still_open, still_pending = [], []
    if close_at_end:
        for sym, p in list(open_pos.items()):
            close(p, rows[sym][last_t]["close"], last_t + bar, "end_of_data")
        curve[last_t + bar] = risk.state.equity
    else:
        for sym, p in open_pos.items():
            px = rows[sym][last_t]["close"]
            still_open.append({"symbol": sym, "side": p.side, "strategy": p.strategy, "qty": p.qty,
                               "entry_price": p.entry_price, "entry_time": p.entry_time, "stop": p.stop,
                               "target": p.target, "last_price": px, "funding": p.funding,
                               "unrealized": p.unrealized(px) + p.funding - p.entry_fee,
                               "bars_held": p.bars_held, "max_hold_bars": p.max_hold_bars,
                               "regime": p.meta.get("regime")})
        for sym, (sig, qty) in pending.items():
            still_pending.append({"symbol": sym, "side": sig.direction, "qty": qty, "stop": sig.stop,
                                  "target": sig.target, "entry_ref": sig.entry_ref,
                                  "fills_at": last_t + bar})

    tdf = pd.DataFrame(trades)
    eq = pd.Series(curve).sort_index()
    risk_state = risk.state.to_dict()
    return BacktestResult(strategy.name, strategy.version, tdf, eq, compute_metrics(tdf, eq, s),
                          risk.state.events, decisions, still_open, still_pending, risk_state)


def compute_metrics(trades: pd.DataFrame, equity: pd.Series, s: Settings) -> dict:
    eq0 = s.starting_equity
    m: dict = {"starting_equity": eq0, "ending_equity": float(equity.iloc[-1]) if len(equity) else eq0}
    m["net_profit"] = m["ending_equity"] - eq0
    m["return_pct"] = 100 * m["net_profit"] / eq0
    peak = equity.cummax()
    m["max_drawdown_pct"] = float(100 * ((equity - peak) / peak).min()) if len(equity) else 0.0
    daily = equity.resample("1D").last().ffill()
    rets = daily.pct_change().dropna()
    m["sharpe"] = float(rets.mean() / rets.std() * math.sqrt(365)) if len(rets) > 2 and rets.std() > 0 else 0.0
    downside = rets[rets < 0]
    m["sortino"] = float(rets.mean() / downside.std() * math.sqrt(365)) if len(downside) > 2 and downside.std() > 0 else 0.0
    n = len(trades)
    m["total_trades"] = n
    if n:
        wins = trades[trades.net_pnl > 0]
        losses = trades[trades.net_pnl <= 0]
        m["win_rate_pct"] = 100 * len(wins) / n
        m["avg_win"] = float(wins.net_pnl.mean()) if len(wins) else 0.0
        m["avg_loss"] = float(losses.net_pnl.mean()) if len(losses) else 0.0
        gl = -losses.net_pnl.sum()
        m["profit_factor"] = float(wins.net_pnl.sum() / gl) if gl > 0 else float("inf")
        m["expectancy"] = float(trades.net_pnl.mean())
        m["gross_profit"] = float(trades.gross_pnl.sum())
        m["total_fees"] = float(trades.fees.sum())
        m["total_funding"] = float(trades.funding.sum())
        m["avg_bars_held"] = float(trades.bars_held.mean())
        m["exit_reasons"] = trades.exit_reason.value_counts().to_dict()
        m["by_symbol"] = trades.groupby("symbol").net_pnl.agg(["count", "sum"]).round(2).to_dict("index")
        mon = trades.set_index(pd.to_datetime(trades.exit_time, utc=True)).net_pnl.resample("ME").sum()
        m["monthly_net"] = {k.strftime("%Y-%m"): round(float(v), 2) for k, v in mon.items()}
    else:
        m.update(win_rate_pct=0.0, profit_factor=0.0, expectancy=0.0, total_fees=0.0, total_funding=0.0)
    return m


def monte_carlo_dd(trades: pd.DataFrame, s: Settings, runs: int = 2000, seed: int = 7) -> dict:
    """Shuffle trade order to see how bad the drawdown could plausibly have been."""
    if len(trades) < 10:
        return {}
    rng = np.random.default_rng(seed)
    pnl = trades.net_pnl.to_numpy()
    dds = []
    for _ in range(runs):
        eq = s.starting_equity + np.cumsum(rng.permutation(pnl))
        eq = np.concatenate([[s.starting_equity], eq])
        peak = np.maximum.accumulate(eq)
        dds.append(((eq - peak) / peak).min() * 100)
    dds = np.array(dds)
    return {"mc_dd_median_pct": float(np.median(dds)), "mc_dd_p95_pct": float(np.percentile(dds, 5))}
