"""Candle validation. Problems are reported, never silently 'fixed' with made-up values."""
from __future__ import annotations

import pandas as pd

from .binance import TF_MS


def validate_ohlcv(df: pd.DataFrame, timeframe: str) -> list[dict]:
    """Return a list of issues found in an OHLCV frame indexed by open_time."""
    issues: list[dict] = []
    if df.empty:
        return [{"issue": "empty"}]
    idx = df.index
    if idx.has_duplicates:
        issues.append({"issue": "duplicate_candles", "count": int(idx.duplicated().sum())})
    if not idx.is_monotonic_increasing:
        issues.append({"issue": "not_sorted"})
    step = pd.Timedelta(milliseconds=TF_MS[timeframe])
    diffs = idx.to_series().diff().dropna()
    gaps = diffs[diffs > step]
    for t, d in gaps.items():
        issues.append({"issue": "missing_candles", "after": str(t - d), "missing": int(d / step) - 1})
    bad_hl = df[(df["high"] < df[["open", "close"]].max(axis=1)) | (df["low"] > df[["open", "close"]].min(axis=1))]
    if len(bad_hl):
        issues.append({"issue": "invalid_high_low", "count": len(bad_hl)})
    nonpos = df[(df[["open", "high", "low", "close"]] <= 0).any(axis=1)]
    if len(nonpos):
        issues.append({"issue": "non_positive_price", "count": len(nonpos)})
    neg_vol = df[df["volume"] < 0]
    if len(neg_vol):
        issues.append({"issue": "negative_volume", "count": len(neg_vol)})
    return issues
