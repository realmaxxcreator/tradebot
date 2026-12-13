"""Synthetic OHLCV generator for tests (regime-switching random walk). Not market data."""
import numpy as np
import pandas as pd


def make_ohlcv(n=6000, tf="15min", seed=1, start="2025-01-01", price=50_000.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq=tf, tz="UTC")
    drift = np.repeat(rng.normal(0, 0.0008, n // 200 + 1), 200)[:n]
    vol = np.repeat(rng.uniform(0.002, 0.006, n // 300 + 1), 300)[:n]
    r = drift + rng.normal(0, 1, n) * vol
    close = price * np.exp(np.cumsum(r))
    open_ = np.concatenate([[price], close[:-1]])
    spread = np.abs(rng.normal(0, 1, n)) * vol * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    volume = rng.lognormal(3, 0.5, n) * (1 + 50 * np.abs(r))
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume,
                       "quote_volume": volume * close, "trades": 1000,
                       "taker_buy_base": volume * rng.uniform(0.3, 0.7, n)}, index=idx)
    df["taker_buy_quote"] = df.taker_buy_base * close
    df.index.name = "open_time"
    df["close_time"] = df.index + pd.Timedelta(tf) - pd.Timedelta(milliseconds=1)
    return df


def resample_1h(df):
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
           "quote_volume": "sum", "trades": "sum", "taker_buy_base": "sum", "taker_buy_quote": "sum"}
    h = df.resample("1h").agg(agg).dropna()
    h["close_time"] = h.index + pd.Timedelta("1h") - pd.Timedelta(milliseconds=1)
    return h
