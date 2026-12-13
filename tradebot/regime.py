"""Transparent rule-based market regime classification."""
from __future__ import annotations

from dataclasses import dataclass

import math

REGIME_VERSION = "regime-1.0"

TREND_UP = "trend_up"
TREND_DOWN = "trend_down"
RANGE = "range"
TRANSITION = "transition"
HIGH_VOL = "high_vol"
UNSTABLE = "unstable"


@dataclass(frozen=True)
class Regime:
    label: str
    confidence: float        # 0..1, how far inside the rule thresholds we are
    vol_state: str           # low / normal / high
    version: str = REGIME_VERSION


def classify(row) -> Regime:
    vals = [row.get(k) for k in ("adx", "ema50", "ema200", "close", "atr_rank", "bar_range_atr")]
    if any(v is None or (isinstance(v, float) and math.isnan(v)) for v in vals):
        return Regime(UNSTABLE, 0.0, "unknown")
    adx, e50, e200, close, atr_rank, bar_range = vals
    vol_state = "high" if atr_rank >= 0.9 else "low" if atr_rank <= 0.2 else "normal"

    # Abnormal candle (e.g. liquidation cascade) or extreme volatility: stand aside.
    if bar_range >= 5 or atr_rank >= 0.98:
        return Regime(UNSTABLE, 1.0, vol_state)
    if vol_state == "high":
        return Regime(HIGH_VOL, min(1.0, (atr_rank - 0.9) / 0.08), vol_state)
    if adx >= 25:
        conf = min(1.0, (adx - 25) / 15)
        if e50 > e200 and close > e50:
            return Regime(TREND_UP, conf, vol_state)
        if e50 < e200 and close < e50:
            return Regime(TREND_DOWN, conf, vol_state)
        return Regime(TRANSITION, 0.3, vol_state)
    if adx <= 20:
        return Regime(RANGE, min(1.0, (20 - adx) / 10), vol_state)
    return Regime(TRANSITION, 0.3, vol_state)
