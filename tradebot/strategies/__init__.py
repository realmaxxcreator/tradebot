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


# ---------------------------------------------------------------------------------------------------
# Owner's strategy families (2026-12-14), EXPERIMENTAL. Rules written once before testing, not tuned.
# Results on 2 years of BTC/ETH are in docs/RESEARCH_LOG.md (none profitable after fees).
_ALL = frozenset({R.TREND_UP, R.TREND_DOWN, R.RANGE, R.TRANSITION, R.HIGH_VOL})

class _Owner(Strategy):
    """Base for the owner's strategy families (2026-12-14): structural stops instead of a fixed ATR stop."""
    allowed_regimes = _ALL
    version = "0.1"
    def sig(self, row, reg, d, stop, reason, rr=2.0, target=None, min_atr=0.5, max_atr=4.0):
        c, a = row["close"], row["atr"]
        risk = (c - stop) if d == "LONG" else (stop - c)
        if not _ok(risk, a) or risk < min_atr * a or risk > max_atr * a:
            return None
        if target is None and rr:
            target = c + rr * risk if d == "LONG" else c - rr * risk
        return Signal(self.name, self.version, d, c, stop, target, reg.label, reason, {})

def _up(r):   return _ok(r["htf_close"], r["htf_ema50"], r["htf_ema200"]) and r["htf_close"] > r["htf_ema50"] > r["htf_ema200"] and r["htf_ema50_slope"] > 0
def _down(r): return _ok(r["htf_close"], r["htf_ema50"], r["htf_ema200"]) and r["htf_close"] < r["htf_ema50"] < r["htf_ema200"] and r["htf_ema50_slope"] < 0

class TrendPullback2(_Owner):
    """1h trend up + 15m pullback to EMA20 + bullish rejection candle. Stop below the pullback low/swing, 2R."""
    name, max_hold_bars, cooldown_bars = "trend_pullback", 48, 8
    def _rules(self, r, reg):
        if not (7 <= r["hour"] <= 20) or not _ok(r["ema20"], r["ema50"], r["atr"], r["rsi"], r["close_pos"]): return None
        a = r["atr"]
        if _up(r) and r["ema20"] > r["ema50"] and r["low"] <= r["ema20"] < r["close"] and r["close"] > r["open"] and r["close_pos"] >= 0.6 and 40 <= r["rsi"] <= 65:
            sl = r["low"] if not _ok(r["swing_low"]) or r["close"] - r["swing_low"] > 3 * a else min(r["low"], r["swing_low"])
            return self.sig(r, reg, "LONG", sl - 0.2 * a, "1h uptrend, pullback to EMA20 rejected")
        if _down(r) and r["ema20"] < r["ema50"] and r["high"] >= r["ema20"] > r["close"] and r["close"] < r["open"] and r["close_pos"] <= 0.4 and 35 <= r["rsi"] <= 60:
            sh = r["high"] if not _ok(r["swing_high"]) or r["swing_high"] - r["close"] > 3 * a else max(r["high"], r["swing_high"])
            return self.sig(r, reg, "SHORT", sh + 0.2 * a, "1h downtrend, pullback to EMA20 rejected")

class SessionBreakout(_Owner):
    """Asian range (00-07 UTC) breakout in London/NY hours with volume, in the 1h trend's direction. Once a day."""
    name, max_hold_bars, cooldown_bars = "session_breakout", 32, 40
    def _rules(self, r, reg):
        if not (7 <= r["hour"] <= 15) or not _ok(r["asia_high"], r["asia_low"], r["atr"], r["rel_volume"], r["prev_close"]): return None
        a, hi, lo = r["atr"], r["asia_high"], r["asia_low"]
        if not (0.5 * a <= hi - lo <= 6 * a) or r["rel_volume"] < 1.3: return None
        mid = (hi + lo) / 2
        if r["close"] > hi >= r["prev_close"] and _ok(r["htf_ema50"]) and r["htf_close"] > r["htf_ema50"]:
            return self.sig(r, reg, "LONG", max(mid, r["close"] - 2 * a), "broke the Asian high on volume")
        if r["close"] < lo <= r["prev_close"] and _ok(r["htf_ema50"]) and r["htf_close"] < r["htf_ema50"]:
            return self.sig(r, reg, "SHORT", min(mid, r["close"] + 2 * a), "broke the Asian low on volume")

class RangeFade(_Owner):
    """No trend (ADX<20, flat 1h EMA): buy rejections at the 12h range low, sell at the high; target the middle."""
    name, max_hold_bars, cooldown_bars = "range_fade", 24, 8
    def _rules(self, r, reg):
        if not _ok(r["adx"], r["dc48_high"], r["dc48_low"], r["atr"], r["htf_ema50_slope"], r["rsi"]): return None
        a, hi, lo = r["atr"], r["dc48_high"], r["dc48_low"]
        if r["adx"] >= 20 or abs(r["htf_ema50_slope"]) > 0.002 or hi - lo < 3 * a: return None
        mid = (hi + lo) / 2
        if r["low"] <= lo + 0.25 * a and r["close"] > max(lo, r["open"]) and r["rsi"] < 40:
            s = self.sig(r, reg, "LONG", min(r["low"], lo) - 0.5 * a, "range low rejected", target=mid)
            if s and (mid - r["close"]) >= (r["close"] - s.stop): return s
        if r["high"] >= hi - 0.25 * a and r["close"] < min(hi, r["open"]) and r["rsi"] > 60:
            s = self.sig(r, reg, "SHORT", max(r["high"], hi) + 0.5 * a, "range high rejected", target=mid)
            if s and (r["close"] - mid) >= (s.stop - r["close"]): return s

class SwingTrend(_Owner):
    """Multi-day: 1h uptrend, pullback near the 1h EMA50, 15m structure turns up. Wide stop, trailing exit, up to 5 days."""
    name, max_hold_bars, cooldown_bars, overnight = "swing", 480, 96, True
    reward_risk, trail_atr = None, 6.0
    def _rules(self, r, reg):
        if not _ok(r["htf_ema50"], r["atr"], r["dc48_low"], r["dc48_high"]): return None
        a, e = r["atr"], r["htf_ema50"]
        if _up(r) and abs(r["close"] - e) <= 1.5 * a and r["bos_up"] == 1:
            return self.sig(r, reg, "LONG", min(r["dc48_low"], e - a) - 0.5 * a, "1h uptrend, pullback to 1h EMA50, structure up", rr=None, min_atr=1.5, max_atr=8)
        if _down(r) and abs(r["close"] - e) <= 1.5 * a and r["bos_down"] == 1:
            return self.sig(r, reg, "SHORT", max(r["dc48_high"], e + a) + 0.5 * a, "1h downtrend, pullback to 1h EMA50, structure down", rr=None, min_atr=1.5, max_atr=8)

class SmartMoney(_Owner):
    """Smart money: liquidity sweep of the previous day's or Asian high/low, then a structure shift (CHoCH/BOS) the other way,
    in the London/NY kill zones. Stop beyond the sweep wick; target the opposite liquidity (or 2.5R)."""
    name, max_hold_bars, cooldown_bars = "smc", 32, 16
    def _rules(self, r, reg):
        h = r["hour"]
        if not (7 <= h <= 10 or 12 <= h <= 16) or not _ok(r["atr"]): return None
        a, c = r["atr"], r["close"]
        if r["sweep_lo_recent"] == 1 and (r["choch_up"] == 1 or r["bos_up"] == 1) and c > r["open"]:
            stop = r["sweep_lo_px"] - 0.2 * a; R1 = c - stop
            t = r["pd_high"] if _ok(r["pd_high"]) and 1.5 * R1 <= r["pd_high"] - c <= 5 * R1 else None
            return self.sig(r, reg, "LONG", stop, "swept sell-side liquidity, structure shifted up", rr=2.5, target=t)
        if r["sweep_hi_recent"] == 1 and (r["choch_down"] == 1 or r["bos_down"] == 1) and c < r["open"]:
            stop = r["sweep_hi_px"] + 0.2 * a; R1 = stop - c
            t = r["pd_low"] if _ok(r["pd_low"]) and 1.5 * R1 <= c - r["pd_low"] <= 5 * R1 else None
            return self.sig(r, reg, "SHORT", stop, "swept buy-side liquidity, structure shifted down", rr=2.5, target=t)


REGISTRY: dict[str, type[Strategy]] = {
    "trend": TrendPullback,
    "breakout": SqueezeBreakout,
    "mean_reversion": BollingerReversion,
    "momentum": Momentum,
    "order_flow": OrderFlow,
    "hybrid": Hybrid,
    "scalp": Scalp,
    "trend_pullback": TrendPullback2,
    "session_breakout": SessionBreakout,
    "range_fade": RangeFade,
    "swing": SwingTrend,
    "smc": SmartMoney,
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
