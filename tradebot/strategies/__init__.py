"""Strategy families. A strategy only PROPOSES a trade; the risk engine decides.

Every strategy:
- has a name and version,
- declares the regimes it is allowed to trade,
- returns a Signal (with stop and target) or None, from one row of features.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .. import regime as R


@dataclass(frozen=True)
class Signal:
    strategy: str
    version: str
    direction: str            # "LONG" or "SHORT"
    entry_ref: float          # close of the decision candle (expected entry)
    stop: float
    target: float | None
    regime: str
    reason: str
    features: dict = field(default_factory=dict)


def _ok(*vals) -> bool:
    return all(v is not None and not (isinstance(v, float) and math.isnan(v)) for v in vals)


class Strategy:
    name = "base"
    version = "0"
    allowed_regimes: frozenset[str] = frozenset()
    max_hold_bars = 32           # 8 hours on 15m
    stop_atr = 1.5
    reward_risk: float | None = 2.0   # None = no fixed profit target
    trail_atr: float | None = None    # chandelier trailing stop distance in ATR (None = off)
    cooldown_bars = 0                 # candles to wait after a trade on a symbol before a new entry

    def generate(self, row: dict) -> Signal | None:
        reg = R.classify(row)
        if reg.label not in self.allowed_regimes:
            return None
        return self._rules(row, reg)

    def _rules(self, row: dict, reg: R.Regime) -> Signal | None:  # pragma: no cover
        raise NotImplementedError

    def _make(self, row, reg, direction, reason, target=None) -> Signal:
        c, a = row["close"], row["atr"]
        rr = self.reward_risk
        if direction == "LONG":
            stop = c - self.stop_atr * a
            tgt = target if target is not None else (c + rr * (c - stop) if rr else None)
        else:
            stop = c + self.stop_atr * a
            tgt = target if target is not None else (c - rr * (stop - c) if rr else None)
        snap = {k: (round(float(v), 8) if isinstance(v, (int, float)) and _ok(v) else None)
                for k, v in row.items() if k in SNAPSHOT_KEYS}
        return Signal(self.name, self.version, direction, c, stop, tgt, reg.label, reason, snap)


SNAPSHOT_KEYS = {"close", "ema20", "ema50", "ema200", "atr", "adx", "rsi", "bb_mid", "bb_up", "bb_lo",
                 "bb_width_rank", "dc_high", "dc_low", "rel_volume", "atr_rank", "htf_close",
                 "htf_ema50", "htf_ema200", "macd_hist", "roc10", "stoch_k", "taker_imbalance", "taker_imb_3",
                 "structure", "funding_rate", "oi_change_1h", "book_imbalance", "flow_delta", "rel_strength"}


class TrendPullback(Strategy):
    """Trade in the direction of an established trend after a pullback to EMA20,
    confirmed by the 1h trend."""
    name = "trend"
    version = "1.0"
    allowed_regimes = frozenset({R.TREND_UP, R.TREND_DOWN})

    def _rules(self, row, reg):
        need = ("close", "low", "high", "ema20", "rsi", "atr", "htf_close", "htf_ema50", "htf_ema200")
        if not _ok(*(row.get(k) for k in need)):
            return None
        c = row["close"]
        htf_up = row["htf_close"] > row["htf_ema50"] > row["htf_ema200"]
        htf_dn = row["htf_close"] < row["htf_ema50"] < row["htf_ema200"]
        if reg.label == R.TREND_UP and htf_up and row["low"] <= row["ema20"] < c and 40 <= row["rsi"] <= 65:
            return self._make(row, reg, "LONG", "pullback to EMA20 in uptrend")
        if reg.label == R.TREND_DOWN and htf_dn and row["high"] >= row["ema20"] > c and 35 <= row["rsi"] <= 60:
            return self._make(row, reg, "SHORT", "pullback to EMA20 in downtrend")
        return None


class SqueezeBreakout(Strategy):
    """Volatility contraction followed by a close outside the 20-bar range on high volume."""
    name = "breakout"
    version = "1.0"
    allowed_regimes = frozenset({R.RANGE, R.TRANSITION})

    def _rules(self, row, reg):
        need = ("close", "dc_high", "dc_low", "bb_width_rank_prev", "rel_volume", "atr")
        if not _ok(*(row.get(k) for k in need)):
            return None
        squeezed = row["bb_width_rank_prev"] <= 0.3
        if not squeezed or row["rel_volume"] < 1.5:
            return None
        if row["close"] > row["dc_high"]:
            return self._make(row, reg, "LONG", "squeeze breakout up")
        if row["close"] < row["dc_low"]:
            return self._make(row, reg, "SHORT", "squeeze breakout down")
        return None


class BollingerReversion(Strategy):
    """In ranging markets, fade closes outside the 2-sigma band back toward the mean."""
    name = "mean_reversion"
    version = "1.0"
    allowed_regimes = frozenset({R.RANGE})
    max_hold_bars = 16

    def _rules(self, row, reg):
        need = ("close", "bb_lo", "bb_up", "bb_mid", "rsi", "atr")
        if not _ok(*(row.get(k) for k in need)):
            return None
        c = row["close"]
        if c < row["bb_lo"] and row["rsi"] < 30:
            sig = self._make(row, reg, "LONG", "below lower band, RSI<30", target=row["bb_mid"])
        elif c > row["bb_up"] and row["rsi"] > 70:
            sig = self._make(row, reg, "SHORT", "above upper band, RSI>70", target=row["bb_mid"])
        else:
            return None
        # Require at least 1:1 reward to risk, otherwise costs dominate.
        if abs(sig.target - c) < abs(c - sig.stop):
            return None
        return sig


class Momentum(Strategy):
    """Strategy D: ride accelerating momentum confirmed by volume and the 1h trend."""
    name = "momentum"
    version = "1.0"
    allowed_regimes = frozenset({R.TREND_UP, R.TREND_DOWN, R.TRANSITION})
    max_hold_bars = 16

    def _rules(self, row, reg):
        need = ("close", "ema20", "roc10", "macd_hist", "mom_accel", "rel_volume", "stoch_k", "atr",
                "htf_close", "htf_ema50")
        if not _ok(*(row.get(k) for k in need)) or row["rel_volume"] < 1.2:
            return None
        c = row["close"]
        if (row["roc10"] > 0 and row["macd_hist"] > 0 and row["mom_accel"] > 0 and c > row["ema20"]
                and row["htf_close"] > row["htf_ema50"] and row["stoch_k"] < 85):
            return self._make(row, reg, "LONG", "accelerating up-momentum with volume")
        if (row["roc10"] < 0 and row["macd_hist"] < 0 and row["mom_accel"] < 0 and c < row["ema20"]
                and row["htf_close"] < row["htf_ema50"] and row["stoch_k"] > 15):
            return self._make(row, reg, "SHORT", "accelerating down-momentum with volume")
        return None


class OrderFlow(Strategy):
    """Strategy E: follow strong aggressive buying/selling. Uses taker volume from every candle;
    when the collector has data, book imbalance and open-interest change must agree too."""
    name = "order_flow"
    version = "1.0"
    allowed_regimes = frozenset({R.TREND_UP, R.TREND_DOWN, R.TRANSITION, R.RANGE})
    max_hold_bars = 12
    stop_atr = 1.2
    reward_risk = 1.5

    def _rules(self, row, reg):
        need = ("close", "taker_imbalance", "taker_imb_3", "close_pos", "rel_volume", "atr")
        if not _ok(*(row.get(k) for k in need)) or row["rel_volume"] < 1.3:
            return None
        book, oi = row.get("book_imbalance"), row.get("oi_change_1h")
        book_ok = lambda sign: not _ok(book) or sign * book > 0          # noqa: E731
        oi_ok = not _ok(oi) or oi > 0                                     # new positions, not just closing
        if row["taker_imbalance"] > 0.15 and row["taker_imb_3"] > 0.08 and row["close_pos"] > 0.7 \
                and book_ok(1) and oi_ok:
            return self._make(row, reg, "LONG", "aggressive buying, close near high")
        if row["taker_imbalance"] < -0.15 and row["taker_imb_3"] < -0.08 and row["close_pos"] < 0.3 \
                and book_ok(-1) and oi_ok:
            return self._make(row, reg, "SHORT", "aggressive selling, close near low")
        return None


class Hybrid(Strategy):
    """Strategy F: pick the family that fits the current regime: trend pullbacks in trends,
    mean reversion in ranges, squeeze breakouts in transitions."""
    name = "hybrid"
    version = "1.0"
    allowed_regimes = frozenset({R.TREND_UP, R.TREND_DOWN, R.RANGE, R.TRANSITION})
    max_hold_bars = 24

    def __init__(self):
        self.parts = {R.TREND_UP: TrendPullback(), R.TREND_DOWN: TrendPullback(),
                      R.RANGE: BollingerReversion(), R.TRANSITION: SqueezeBreakout()}

    def _rules(self, row, reg):
        part = self.parts.get(reg.label)
        if part is None:
            return None
        for k in ("stop_atr", "reward_risk"):
            if k in self.__dict__:
                setattr(part, k, getattr(self, k))
        sig = part._rules(row, reg)
        if sig is None:
            return None
        return Signal(self.name, self.version, sig.direction, sig.entry_ref, sig.stop, sig.target, sig.regime,
                      f"{part.name}: {sig.reason}", sig.features)


class Scalp(Strategy):
    """EXPERIMENTAL (owner's high-win-rate experiment, 2026-12-13). Small, quick targets so most trades win:
    trend pullbacks in trends, fading stretched moves (outside the 2-sigma band with RSI extreme) otherwise.
    Target = 0.5 x the stop distance, so each loss is about twice a win. On 2 years of real data it lost
    money after fees (docs/RESEARCH_LOG.md); it exists so the owner can test the idea in paper trading."""
    name = "scalp"
    version = "0.1"
    allowed_regimes = frozenset({R.TREND_UP, R.TREND_DOWN, R.RANGE, R.TRANSITION})
    reward_risk = 0.5
    stop_atr = 1.5
    max_hold_bars = 16

    def _rules(self, row, reg):
        if reg.label in (R.TREND_UP, R.TREND_DOWN):
            sig = TrendPullback._rules(self, row, reg)
            return sig
        need = ("close", "bb_lo", "bb_up", "rsi", "atr")
        if not _ok(*(row.get(k) for k in need)):
            return None
        if row["close"] < row["bb_lo"] and row["rsi"] < 30:
            return self._make(row, reg, "LONG", "stretched below the band, quick bounce")
        if row["close"] > row["bb_up"] and row["rsi"] > 70:
            return self._make(row, reg, "SHORT", "stretched above the band, quick pullback")
        return None


REGISTRY: dict[str, type[Strategy]] = {
    "trend": TrendPullback,
    "breakout": SqueezeBreakout,
    "mean_reversion": BollingerReversion,
    "momentum": Momentum,
    "order_flow": OrderFlow,
    "hybrid": Hybrid,
    "scalp": Scalp,
}


def get_strategy(name: str, **params) -> Strategy:
    """Create a strategy; params (stop_atr, reward_risk, max_hold_bars) override class defaults,
    which is how walk-forward and sensitivity analysis test parameter variants."""
    st = REGISTRY[name]()
    for k, v in params.items():
        if not hasattr(st, k):
            raise ValueError(f"unknown parameter {k} for {name}")
        setattr(st, k, v)
    if params:
        st.version = st.version + "+" + ",".join(f"{k}={v}" for k, v in sorted(params.items()))
    return st


def prepare(features):
    """Columns some strategies need from the previous bar (still no look-ahead)."""
    features = features.copy()
    features["bb_width_rank_prev"] = features["bb_width_rank"].shift(1)
    return features
