"""Feature store: one place where every indicator is defined. Strategies never compute
their own indicators. Every feature at row t uses only candles up to and including t
(t's candle must be closed before the row is used for a decision)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .data.binance import TF_MS

FEATURE_SET_VERSION = "fs-2.2"


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def wilder(s: pd.Series, n: int) -> pd.Series:
    """Wilder smoothing: seeded with the simple mean of the first n valid values,
    then avg_t = avg_{t-1} + (x_t - avg_{t-1}) / n. Matches the classic RSI/ATR/ADX definition."""
    x = s.to_numpy(dtype=float)
    out = np.full(len(x), np.nan)
    valid = ~np.isnan(x)
    run = 0
    start = -1
    for i, v in enumerate(valid):
        run = run + 1 if v else 0
        if run == n:
            start = i
            break
    if start < 0:
        return pd.Series(out, index=s.index)
    out[start] = x[start - n + 1:start + 1].mean()
    for i in range(start + 1, len(x)):
        xi = x[i]
        out[i] = out[i - 1] if np.isnan(xi) else out[i - 1] + (xi - out[i - 1]) / n
    return pd.Series(out, index=s.index)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    return pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return wilder(true_range(df), n)


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = wilder(d.clip(lower=0), n)
    dn = wilder(-d.clip(upper=0), n)
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn != 0, 100.0).where(up.notna())


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up_move = df["high"].diff()
    dn_move = -df["low"].diff()
    plus_dm = np.where((up_move > dn_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((dn_move > up_move) & (dn_move > 0), dn_move, 0.0)
    tr = wilder(true_range(df), n)
    plus_di = 100 * wilder(pd.Series(plus_dm, index=df.index), n) / tr
    minus_di = 100 * wilder(pd.Series(minus_dm, index=df.index), n) / tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return wilder(dx, n)


def rolling_pct_rank(s: pd.Series, n: int) -> pd.Series:
    """Share of the previous n-1 values that are below the current value (0..1).
    NaN if the n-value window has any missing value. Vectorized (fast in the browser too)."""
    x = s.to_numpy(dtype=float)
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        w = np.lib.stride_tricks.sliding_window_view(x, n)
        r = (w[:, :-1] < w[:, -1:]).mean(axis=1)
        r[np.isnan(w).any(axis=1)] = np.nan
        out[n - 1:] = r
    return pd.Series(out, index=s.index)


def compute_features(df: pd.DataFrame) -> pd.DataFrame:
    """Signal-timeframe features. Input: OHLCV indexed by open_time."""
    f = pd.DataFrame(index=df.index)
    c = df["close"]
    f["close"] = c
    f["open"] = df["open"]
    f["high"] = df["high"]
    f["low"] = df["low"]
    f["ema20"] = ema(c, 20)
    f["ema50"] = ema(c, 50)
    f["ema200"] = ema(c, 200)
    f["atr"] = atr(df, 14)
    f["atr_pct"] = f["atr"] / c
    f["atr_rank"] = rolling_pct_rank(f["atr_pct"], 200)
    f["adx"] = adx(df, 14)
    f["rsi"] = rsi(c, 14)
    sma20 = c.rolling(20).mean()
    sd20 = c.rolling(20).std(ddof=0)
    f["bb_mid"] = sma20
    f["bb_up"] = sma20 + 2 * sd20
    f["bb_lo"] = sma20 - 2 * sd20
    f["bb_width"] = (f["bb_up"] - f["bb_lo"]) / sma20
    f["bb_width_rank"] = rolling_pct_rank(f["bb_width"], 200)
    # Donchian channel of the PREVIOUS 20 candles (excludes the current one).
    f["dc_high"] = df["high"].shift(1).rolling(20).max()
    f["dc_low"] = df["low"].shift(1).rolling(20).min()
    # 12-hour Donchian channel (48 previous candles) and today's range so far (UTC day, previous candles only)
    f["dc48_high"] = df["high"].shift(1).rolling(48).max()
    f["dc48_low"] = df["low"].shift(1).rolling(48).min()
    day = df.index.floor("1D")
    prev_hi = df["high"].shift(1).where(day == day.to_series(index=df.index).shift(1))
    prev_lo = df["low"].shift(1).where(day == day.to_series(index=df.index).shift(1))
    f["day_high"] = prev_hi.groupby(day).cummax()
    f["day_low"] = prev_lo.groupby(day).cummin()
    f["rel_volume"] = df["volume"] / df["volume"].shift(1).rolling(20).mean()
    f["taker_imbalance"] = (2 * df["taker_buy_base"] - df["volume"]) / df["volume"].replace(0, np.nan)
    f["bar_range_atr"] = (df["high"] - df["low"]) / f["atr"].shift(1)

    # --- trend
    f["sma50"] = c.rolling(50).mean()
    f["dist_ema50_atr"] = (c - f["ema50"]) / f["atr"]
    f["dist_ema200_atr"] = (c - f["ema200"]) / f["atr"]
    f["ema50_slope"] = f["ema50"].diff(5) / f["atr"]
    # --- momentum
    m12, m26 = ema(c, 12), ema(c, 26)
    f["macd"] = (m12 - m26) / c
    f["macd_signal"] = f["macd"].ewm(span=9, adjust=False, min_periods=9).mean()
    f["macd_hist"] = f["macd"] - f["macd_signal"]
    f["roc10"] = c.pct_change(10)
    f["mom_accel"] = f["roc10"].diff(3)
    lo14, hi14 = df["low"].rolling(14).min(), df["high"].rolling(14).max()
    f["stoch_k"] = (100 * (c - lo14) / (hi14 - lo14).replace(0, np.nan)).rolling(3).mean()
    f["stoch_d"] = f["stoch_k"].rolling(3).mean()
    # --- volatility
    lr = np.log(c).diff()
    f["hist_vol"] = lr.rolling(96).std() * np.sqrt(96 * 365)      # annualized, 1 day of 15m bars
    f["realized_vol"] = np.sqrt((lr ** 2).rolling(16).sum())       # last 4 hours, not annualized
    f["vol_ratio"] = f["atr"] / f["atr"].rolling(50).mean()        # >1 expansion, <1 contraction
    f["vol_expansion"] = (f["vol_ratio"] > 1.3).astype(float).where(f["vol_ratio"].notna())
    f["vol_contraction"] = (f["vol_ratio"] < 0.7).astype(float).where(f["vol_ratio"].notna())
    # --- volume / order flow from candles (taker buy volume is in every Binance kline)
    f["vol_sma20"] = df["volume"].rolling(20).mean()
    delta = 2 * df["taker_buy_base"] - df["volume"]
    f["volume_delta"] = delta / f["vol_sma20"]
    f["cvd_96"] = delta.rolling(96).sum() / df["volume"].rolling(96).sum()
    f["taker_imb_3"] = delta.rolling(3).sum() / df["volume"].rolling(3).sum()
    f["close_pos"] = (c - df["low"]) / (df["high"] - df["low"]).replace(0, np.nan)   # 0 = low, 1 = high
    # --- market structure
    f = f.join(market_structure(df, k=3))
    # --- sessions and liquidity levels (UTC): previous day's high/low, Asian range, recent sweeps
    f = f.join(session_features(df))
    return f


def session_features(df: pd.DataFrame, sweep_bars: int = 12) -> pd.DataFrame:
    """Hour of day, the previous UTC day's high/low, the Asian range (00:00-07:00 UTC, known from 07:00 on),
    and whether price swept one of those levels (wick through, close back inside) in the last `sweep_bars`
    candles. Only finished candles are used."""
    idx = df.index
    out = pd.DataFrame(index=idx)
    out["hour"] = idx.hour.astype(float)
    day = idx.normalize()
    d = df[["high", "low"]].resample("1D").agg({"high": "max", "low": "min"}).shift(1)
    out["pd_high"] = d["high"].reindex(day).values
    out["pd_low"] = d["low"].reindex(day).values
    early = df[idx.hour < 7]
    asia = early.groupby(early.index.normalize()).agg(ah=("high", "max"), al=("low", "min"))
    out["asia_high"] = asia["ah"].reindex(day).values
    out["asia_low"] = asia["al"].reindex(day).values
    out.loc[idx.hour < 7, ["asia_high", "asia_low"]] = np.nan
    out["prev_close"] = df["close"].shift(1)
    sw_lo = np.zeros(len(df), bool)
    sw_hi = np.zeros(len(df), bool)
    for lo, hi in (("pd_low", "pd_high"), ("asia_low", "asia_high")):
        sw_lo |= ((df["low"] < out[lo]) & (df["close"] > out[lo])).fillna(False).values
        sw_hi |= ((df["high"] > out[hi]) & (df["close"] < out[hi])).fillna(False).values
    out["sweep_lo_recent"] = pd.Series(sw_lo.astype(float), idx).rolling(sweep_bars, min_periods=1).max()
    out["sweep_hi_recent"] = pd.Series(sw_hi.astype(float), idx).rolling(sweep_bars, min_periods=1).max()
    out["sweep_lo_px"] = df["low"].rolling(sweep_bars, min_periods=1).min()
    out["sweep_hi_px"] = df["high"].rolling(sweep_bars, min_periods=1).max()
    return out


def market_structure(df: pd.DataFrame, k: int = 3) -> pd.DataFrame:
    """Swing highs/lows (fractals of width k), HH/HL/LH/LL, break of structure and change of character.
    A swing at bar i needs k later bars to be confirmed, so it only becomes known at bar i + k:
    every column here uses data up to the current bar only."""
    h, l, c = df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)
    n = len(df)
    last_hi = np.full(n, np.nan); prev_hi = np.full(n, np.nan)
    last_lo = np.full(n, np.nan); prev_lo = np.full(n, np.nan)
    lh = ph = ll = pl = np.nan
    for t in range(n):
        i = t - k
        if i - k >= 0:
            if h[i] == h[i - k:t + 1].max() and (h[i] > h[i - k:i]).all():
                ph, lh = lh, h[i]
            if l[i] == l[i - k:t + 1].min() and (l[i] < l[i - k:i]).all():
                pl, ll = ll, l[i]
        last_hi[t], prev_hi[t], last_lo[t], prev_lo[t] = lh, ph, ll, pl
    out = pd.DataFrame(index=df.index)
    out["swing_high"] = last_hi
    out["swing_low"] = last_lo
    hh = last_hi > prev_hi
    hl = last_lo > prev_lo
    structure = np.where(hh & hl, 1.0, np.where(~hh & ~hl & ~np.isnan(prev_hi) & ~np.isnan(prev_lo), -1.0, 0.0))
    structure[np.isnan(prev_hi) | np.isnan(prev_lo)] = np.nan
    out["structure"] = structure                      # +1 HH+HL, -1 LH+LL, 0 mixed
    prev_c = np.concatenate([[np.nan], c[:-1]])
    up_break = (c > last_hi) & ~(prev_c > last_hi)    # first close above the last swing high
    dn_break = (c < last_lo) & ~(prev_c < last_lo)
    out["bos_up"] = (up_break & (structure >= 0)).astype(float)
    out["bos_down"] = (dn_break & (structure <= 0)).astype(float)
    out["choch_up"] = (up_break & (structure == -1)).astype(float)
    out["choch_down"] = (dn_break & (structure == 1)).astype(float)
    return out


def add_cross_features(feats: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Relative strength between the traded symbols (e.g. BTC vs ETH), same timestamps only."""
    if len(feats) < 2:
        return feats
    syms = list(feats)
    out = {}
    for s in syms:
        others = [feats[o]["roc10"] for o in syms if o != s]
        other = pd.concat(others, axis=1).mean(axis=1)
        f = feats[s].copy()
        f["rel_strength"] = f["roc10"] - other.reindex(f.index)
        out[s] = f
    return out


def derivatives_features(index: pd.DatetimeIndex, tf: str, funding: pd.Series | None = None,
                         oi: pd.Series | None = None, orderflow: pd.DataFrame | None = None,
                         book: pd.DataFrame | None = None, liq: pd.DataFrame | None = None) -> pd.DataFrame:
    """Funding, open interest, true aggressor flow, book imbalance and liquidation imbalance,
    aligned to candles. A candle opened at t is decided at t + tf: only data with a timestamp
    at or before that moment is used (last known value for funding / OI, window sums for flows)."""
    step = pd.Timedelta(milliseconds=TF_MS[tf])
    out = pd.DataFrame(index=index)
    decided = pd.Series(index + step, index=index)

    def asof(series: pd.Series) -> pd.Series:
        s_ = series.dropna().sort_index()
        if s_.empty:
            return pd.Series(np.nan, index=index)
        pos = s_.index.searchsorted(decided.to_numpy(), side="right") - 1
        vals = np.where(pos >= 0, s_.to_numpy()[np.clip(pos, 0, None)], np.nan)
        return pd.Series(vals, index=index)

    if funding is not None and len(funding):
        out["funding_rate"] = asof(funding)
        out["funding_change"] = out["funding_rate"].diff(32)        # vs ~8h ago (one funding period)
    if oi is not None and len(oi):
        oi_now = asof(oi)
        out["oi"] = oi_now
        out["oi_change_1h"] = oi_now.pct_change(4)
    if orderflow is not None and len(orderflow):
        of = orderflow.copy()
        of["bar"] = of.index.floor(step)
        g = of.groupby("bar")[["buy_qty", "sell_qty", "large_qty"]].sum().reindex(index)
        tot = g["buy_qty"] + g["sell_qty"]
        out["flow_delta"] = (g["buy_qty"] - g["sell_qty"]) / tot.replace(0, np.nan)
        out["large_share"] = g["large_qty"] / tot.replace(0, np.nan)
    if book is not None and len(book):
        b = book.copy()
        b["bar"] = b.index.floor(step)
        g = b.groupby("bar")[["imbalance", "imbalance_5", "spread_bps"]].mean().reindex(index)
        out["book_imbalance"] = g["imbalance"]
        out["book_imbalance_5"] = g["imbalance_5"]
        out["spread_bps"] = g["spread_bps"]
    if liq is not None and len(liq):
        lq = liq.copy()
        lq["bar"] = lq.index.floor(step)
        lq["signed"] = np.where(lq["side"] == "SELL", -lq["notional"], lq["notional"])   # SELL = longs liquidated
        g = lq.groupby("bar").agg(signed=("signed", "sum"), total=("notional", "sum")).reindex(index)
        out["liq_imbalance"] = (g["signed"] / g["total"]).fillna(0.0)
        out["liq_notional"] = g["total"].fillna(0.0)
    return out


def compute_htf_features(df_htf: pd.DataFrame) -> pd.DataFrame:
    f = pd.DataFrame(index=df_htf.index)
    f["htf_close"] = df_htf["close"]
    f["htf_ema50"] = ema(df_htf["close"], 50)
    f["htf_ema200"] = ema(df_htf["close"], 200)
    f["htf_ema50_slope"] = f["htf_ema50"].diff(3) / f["htf_ema50"]
    return f


def align_htf(ltf: pd.DataFrame, htf: pd.DataFrame, ltf_tf: str, htf_tf: str) -> pd.DataFrame:
    """Attach higher-timeframe features without look-ahead: an HTF candle opened at T is
    usable only from T + its duration. An LTF row opened at t is decided at t + its duration."""
    h = htf.copy()
    h["available_at"] = h.index + pd.Timedelta(milliseconds=TF_MS[htf_tf])
    h = h.reset_index(drop=True).sort_values("available_at")
    l = ltf.copy()
    l["decided_at"] = l.index + pd.Timedelta(milliseconds=TF_MS[ltf_tf])
    l["_ot"] = l.index
    merged = pd.merge_asof(l.sort_values("decided_at"), h, left_on="decided_at",
                           right_on="available_at", direction="backward")
    return merged.set_index("_ot").rename_axis("open_time").drop(columns=["available_at"])


def build(df_ltf: pd.DataFrame, df_htf: pd.DataFrame, ltf_tf: str, htf_tf: str,
          extra: pd.DataFrame | None = None) -> pd.DataFrame:
    f = align_htf(compute_features(df_ltf), compute_htf_features(df_htf), ltf_tf, htf_tf)
    if extra is not None and len(extra.columns):
        f = f.join(extra, how="left")
        if "oi_change_1h" in f:
            # +1 when price and OI move in opposite directions over the last hour (possible exhaustion)
            pc = f["close"].pct_change(4)
            f["price_oi_divergence"] = (np.sign(pc) != np.sign(f["oi_change_1h"])).astype(float).where(
                f["oi_change_1h"].notna())
    return f


WARMUP_BARS = 400  # enough for ema200 + 200-bar rank windows on the signal timeframe
