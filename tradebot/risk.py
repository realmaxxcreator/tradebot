"""Independent risk engine. Strategies propose; this module decides.
The same class is used by the backtester and the paper trader."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from .config import Settings


@dataclass
class SymbolFilters:
    step_size: float = 0.001
    min_qty: float = 0.001
    min_notional: float = 5.0
    tick_size: float = 0.1


DEFAULT_FILTERS = {
    # Fallbacks only; the paper trader refreshes these from exchangeInfo on start.
    "BTCUSDT": SymbolFilters(step_size=0.001, min_qty=0.001, min_notional=100.0, tick_size=0.1),
    "ETHUSDT": SymbolFilters(step_size=0.001, min_qty=0.001, min_notional=20.0, tick_size=0.01),
    "XAUUSDT": SymbolFilters(step_size=0.001, min_qty=0.001, min_notional=5.0, tick_size=0.01),   # gold
}


@dataclass
class OpenExposure:
    symbol: str
    side: str          # LONG / SHORT
    notional: float


@dataclass
class Decision:
    approved: bool
    reason: str
    qty: float = 0.0
    risk_amount: float = 0.0


@dataclass
class RiskState:
    equity: float                      # realized equity (cash + realized PnL)
    high_water_mark: float
    day: str                           # YYYY-MM-DD (UTC)
    day_start_equity: float
    week: str                          # ISO year-week
    week_start_equity: float
    consecutive_losses: int = 0
    disabled_until_next_day: bool = False
    halted: bool = False               # needs a manual reset (drawdown / kill switch)
    halt_reason: str = ""
    events: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("events", None)
        return d


def _week_key(t: datetime) -> str:
    y, w, _ = t.isocalendar()
    return f"{y}-W{w:02d}"


class RiskEngine:
    def __init__(self, settings: Settings, state: RiskState | None = None, now: datetime | None = None):
        self.s = settings
        if state is None:
            now = now or datetime.utcnow()
            eq = settings.starting_equity
            state = RiskState(eq, eq, now.date().isoformat(), eq, _week_key(now), eq)
        self.state = state

    # ------------------------------------------------------------ bookkeeping
    def _event(self, kind: str, **detail):
        self.state.events.append({"kind": kind, **detail})

    def roll(self, now: datetime) -> None:
        """Call on every tick/bar. Handles day and week boundaries (UTC)."""
        day = now.date().isoformat()
        if day != self.state.day:
            self.state.day = day
            self.state.day_start_equity = self.state.equity
            self.state.consecutive_losses = 0
            if self.state.disabled_until_next_day:
                self.state.disabled_until_next_day = False
                self._event("daily_reenable", day=day)
        wk = _week_key(now)
        if wk != self.state.week:
            self.state.week = wk
            self.state.week_start_equity = self.state.equity

    def on_trade_closed(self, net_pnl: float, now: datetime) -> None:
        st = self.state
        st.equity += net_pnl
        st.high_water_mark = max(st.high_water_mark, st.equity)
        st.consecutive_losses = st.consecutive_losses + 1 if net_pnl < 0 else 0
        self._check_limits(now)

    def _check_limits(self, now: datetime, unrealized: float = 0.0) -> None:
        st = self.state
        eq = st.equity + unrealized
        if eq <= st.day_start_equity * (1 - self.s.max_daily_loss) and not st.disabled_until_next_day:
            st.disabled_until_next_day = True
            self._event("daily_loss_limit", equity=eq, day_start=st.day_start_equity, at=now)
        if eq <= st.week_start_equity * (1 - self.s.max_weekly_loss) and not st.halted:
            st.halted, st.halt_reason = True, "weekly_loss_limit"
            self._event("weekly_loss_limit", equity=eq, week_start=st.week_start_equity, at=now)
        if eq <= st.high_water_mark * (1 - self.s.max_drawdown) and not st.halted:
            st.halted, st.halt_reason = True, "max_drawdown"
            self._event("max_drawdown", equity=eq, hwm=st.high_water_mark, at=now)
        tgt = getattr(self.s, "daily_profit_target", None)
        if tgt and unrealized == 0.0 and eq >= st.day_start_equity * (1 + tgt) and not st.disabled_until_next_day:
            st.disabled_until_next_day = True
            self._event("daily_target_reached", equity=eq, day_start=st.day_start_equity, at=now)
        if st.consecutive_losses >= self.s.max_consecutive_losses and not st.disabled_until_next_day:
            st.disabled_until_next_day = True
            self._event("consecutive_losses", count=st.consecutive_losses, at=now)

    def halt(self, reason: str) -> None:
        self.state.halted, self.state.halt_reason = True, reason
        self._event("halt", reason=reason)

    def manual_reset(self) -> None:
        """Explicit, authorized reset. Does not erase losses: the HWM stays where it was
        unless the operator approves a new reference equity."""
        self.state.halted, self.state.halt_reason = False, ""
        self.state.disabled_until_next_day = False
        self.state.consecutive_losses = 0
        self._event("manual_reset")

    # ------------------------------------------------------------ time rules
    def minutes_to_cutoff(self, now: datetime) -> float:
        cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=self.s.cutoff_minutes)
        return (cutoff - now).total_seconds() / 60

    def past_cutoff(self, now: datetime) -> bool:
        return self.minutes_to_cutoff(now) <= 0

    # ------------------------------------------------------------ decision
    def evaluate(self, *, symbol: str, direction: str, entry: float, stop: float, now: datetime,
                 open_exposure: list[OpenExposure], data_age_s: float = 0.0,
                 unrealized: float = 0.0, filters: SymbolFilters | None = None) -> Decision:
        s, st = self.s, self.state
        self.roll(now)
        self._check_limits(now, unrealized)
        if st.halted:
            return Decision(False, f"halted: {st.halt_reason}")
        if st.disabled_until_next_day:
            return Decision(False, "trading disabled for the rest of the day")
        if data_age_s > s.max_data_staleness_s:
            return Decision(False, f"stale data ({data_age_s:.0f}s)")
        mtc = self.minutes_to_cutoff(now)
        if mtc <= s.no_new_entries_minutes:
            return Decision(False, "too close to daily cutoff")
        if len(open_exposure) >= s.max_concurrent_positions:
            return Decision(False, "max concurrent positions")
        if any(p.symbol == symbol for p in open_exposure):
            return Decision(False, "position already open on symbol")
        if s.block_correlated_same_direction:
            for grp in s.correlated_groups:
                if symbol in grp and any(p.symbol in grp and p.side == direction for p in open_exposure):
                    return Decision(False, "correlated same-direction exposure")
        if direction == "LONG" and not stop < entry or direction == "SHORT" and not stop > entry:
            return Decision(False, "stop on wrong side of entry")
        if not all(map(math.isfinite, (entry, stop))) or entry <= 0:
            return Decision(False, "invalid prices")

        f = filters or DEFAULT_FILTERS.get(symbol, SymbolFilters())
        equity = st.equity + min(unrealized, 0.0)       # be conservative with open losses
        risk_amount = equity * s.risk_per_trade
        cost_per_unit = entry * 2 * (s.taker_fee + s.slippage_bps / 10_000)
        loss_per_unit = abs(entry - stop) + cost_per_unit
        qty = risk_amount / loss_per_unit
        # Leverage cap on TOTAL notional (open + new).
        room = s.max_leverage * equity - sum(p.notional for p in open_exposure)
        qty = min(qty, max(room, 0.0) / entry)
        qty = math.floor(qty / f.step_size) * f.step_size
        qty = round(qty, 10)
        if qty < f.min_qty or qty * entry < f.min_notional:
            return Decision(False, "size below exchange minimum (equity too small for this stop)")
        return Decision(True, "approved", qty, qty * loss_per_unit)
