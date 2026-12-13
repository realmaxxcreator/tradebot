"""Shared position and fill logic, used identically by backtest and paper trading."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import Settings


@dataclass
class Position:
    symbol: str
    side: str                 # LONG / SHORT
    strategy: str
    qty: float
    entry_price: float
    stop: float
    target: float | None
    entry_time: datetime
    entry_fee: float
    max_hold_bars: int
    bars_held: int = 0
    funding: float = 0.0
    id: int | None = None
    meta: dict = field(default_factory=dict)

    @property
    def sign(self) -> int:
        return 1 if self.side == "LONG" else -1

    def notional(self, price: float | None = None) -> float:
        return self.qty * (price or self.entry_price)

    def unrealized(self, price: float) -> float:
        return self.sign * (price - self.entry_price) * self.qty


def slip(price: float, side: str, is_entry: bool, s: Settings) -> float:
    """Adverse slippage: buys fill higher, sells fill lower."""
    buying = (side == "LONG") == is_entry
    k = s.slippage_bps / 10_000
    return price * (1 + k) if buying else price * (1 - k)


def fee(price: float, qty: float, s: Settings) -> float:
    return price * qty * s.taker_fee


def check_exit_on_bar(p: Position, o: float, h: float, l: float) -> tuple[str, float] | None:
    """Stop / target check on one candle. If both could have been hit inside the same
    candle we assume the STOP happened first (conservative). Gaps fill at the open."""
    if p.side == "LONG":
        if o <= p.stop:
            return "stop", o
        if l <= p.stop:
            return "stop", p.stop
        if p.target is not None and o >= p.target:
            return "target", o
        if p.target is not None and h >= p.target:
            return "target", p.target
    else:
        if o >= p.stop:
            return "stop", o
        if h >= p.stop:
            return "stop", p.stop
        if p.target is not None and o <= p.target:
            return "target", o
        if p.target is not None and l <= p.target:
            return "target", p.target
    return None


def trail_stop(p: Position, high: float, low: float, atr: float, trail_atr: float) -> None:
    """Chandelier trailing stop, updated after a candle has CLOSED (so it applies from the next candle):
    long: best high since entry - trail_atr x ATR; short: best low since entry + trail_atr x ATR.
    The stop only ever moves in the trade's favour."""
    if not trail_atr or atr is None or atr != atr or atr <= 0:
        return
    if p.side == "LONG":
        best = max(p.meta.get("best", high), high)
        p.meta["best"] = best
        p.stop = max(p.stop, best - trail_atr * atr)
    else:
        best = min(p.meta.get("best", low), low)
        p.meta["best"] = best
        p.stop = min(p.stop, best + trail_atr * atr)


def check_exit_on_price(p: Position, price: float) -> tuple[str, float] | None:
    if p.side == "LONG":
        if price <= p.stop:
            return "stop", price
        if p.target is not None and price >= p.target:
            return "target", price
    else:
        if price >= p.stop:
            return "stop", price
        if p.target is not None and price <= p.target:
            return "target", price
    return None


def close_pnl(p: Position, raw_exit: float, s: Settings) -> dict:
    exit_px = slip(raw_exit, p.side, is_entry=False, s=s)
    gross = p.sign * (exit_px - p.entry_price) * p.qty
    exit_fee = fee(exit_px, p.qty, s)
    net = gross - p.entry_fee - exit_fee + p.funding
    return {"exit_price": exit_px, "gross": gross, "exit_fee": exit_fee, "net": net}


def funding_payment(p: Position, mark: float, rate: float) -> float:
    """Positive rate: longs pay shorts. Returns the cash flow to this position."""
    return -p.sign * p.qty * mark * rate
