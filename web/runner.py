"""Browser runner: runs the real tradebot engine inside Pyodide (the artifact page).
No network and no database there, so this module:
- installs tiny stand-ins for psycopg / httpx / pydantic_settings (never used by the engine paths here),
- loads candles from Binance CSV files the user uploads (data.binance.vision format) or synthetic sample data,
- exposes run_compare() and run_replay(), which return JSON for the page.
The same file works in normal Python for local checks."""
from __future__ import annotations

import io
import json
import sys
import types


def install_shims() -> None:
    try:
        import pydantic_settings  # noqa: F401
    except ImportError:
        from pydantic import BaseModel, ConfigDict
        m = types.ModuleType("pydantic_settings")
        m.BaseSettings = BaseModel
        m.SettingsConfigDict = lambda **kw: ConfigDict(extra="ignore")
        sys.modules["pydantic_settings"] = m
    for name in ("psycopg", "httpx"):
        try:
            __import__(name)
        except ImportError:
            m = types.ModuleType(name)

            def _unavailable(*a, **k):
                raise RuntimeError(f"{name} is not available in the browser build")
            m.connect = m.Client = _unavailable
            m.Connection = object
            m.TransportError = m.HTTPStatusError = Exception
            sys.modules[name] = m
            if name == "psycopg":
                rows = types.ModuleType("psycopg.rows")
                rows.dict_row = None
                sys.modules["psycopg.rows"] = rows
                m.rows = rows


install_shims()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from tradebot.backtest import monte_carlo_dd, run_backtest  # noqa: E402
from tradebot.config import Settings  # noqa: E402
from tradebot.features import add_cross_features, build  # noqa: E402
from tradebot.research import compare, regime_report, sensitivity, walk_forward  # noqa: E402
from tradebot.strategies import REGISTRY, get_strategy  # noqa: E402

DATA: dict[str, pd.DataFrame] = {}   # symbol -> 15m candles
DATA_SOURCE: dict[str, str] = {}

KCOLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "trades",
         "taker_buy_base", "taker_buy_quote", "ignore"]


def _resample_1h(df: pd.DataFrame) -> pd.DataFrame:
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
           "quote_volume": "sum", "trades": "sum", "taker_buy_base": "sum", "taker_buy_quote": "sum"}
    h = df.resample("1h").agg(agg).dropna()
    # keep only complete hours (4 candles of 15m)
    counts = df["close"].resample("1h").count()
    h = h[counts.reindex(h.index) == 4]
    h["close_time"] = h.index + pd.Timedelta("1h") - pd.Timedelta(milliseconds=1)
    return h


def parse_binance_csv(text: str) -> pd.DataFrame:
    """Binance monthly/daily kline CSV (with or without header). Timestamps in ms or µs."""
    first = text.lstrip().split("\n", 1)[0]
    header = 0 if first[:1].isalpha() else None
    df = pd.read_csv(io.StringIO(text), header=header)
    df = df.iloc[:, :12]
    df.columns = KCOLS
    unit = "us" if df["open_time"].iloc[0] > 10**14 else "ms"
    df["open_time"] = pd.to_datetime(df["open_time"], unit=unit, utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], unit=unit, utc=True)
    for c in ["open", "high", "low", "close", "volume", "quote_volume", "taker_buy_base", "taker_buy_quote"]:
        df[c] = df[c].astype(float)
    return df.drop(columns=["ignore"]).set_index("open_time").sort_index()


def add_csv(symbol: str, text: str, label: str) -> str:
    df = parse_binance_csv(text)
    step = df.index.to_series().diff().median()
    if step != pd.Timedelta("15min"):
        raise ValueError(f"{label}: expected 15m candles, found {step}")
    old = DATA.get(symbol) if DATA_SOURCE.get(symbol) == "csv" else None
    df = pd.concat([old, df]) if old is not None else df
    df = df[~df.index.duplicated(keep="last")].sort_index()
    DATA[symbol] = df
    DATA_SOURCE[symbol] = "csv"
    return summary()


def load_sample(days: int = 180) -> str:
    """Synthetic random-walk candles with regime changes. NOT market data."""
    from synth import make_ohlcv
    n = days * 96
    start = (pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    for i, (sym, px) in enumerate((("BTCUSDT", 60_000.0), ("ETHUSDT", 3_000.0))):
        DATA[sym] = make_ohlcv(n, seed=101 + i, start=start, price=px)
        DATA_SOURCE[sym] = "sample"
    return summary()


def clear() -> str:
    DATA.clear()
    DATA_SOURCE.clear()
    return summary()


def summary() -> str:
    out = []
    for sym, df in DATA.items():
        step = pd.Timedelta("15min")
        expected = int((df.index[-1] - df.index[0]) / step) + 1
        out.append({"symbol": sym, "source": DATA_SOURCE[sym], "candles": len(df),
                    "start": str(df.index[0])[:16], "end": str(df.index[-1])[:16],
                    "missing": expected - len(df), "last_close": float(df.close.iloc[-1])})
    return json.dumps(out)


def _settings(cfg: dict) -> Settings:
    syms = [s for s in ("BTCUSDT", "ETHUSDT") if s in DATA]
    if not syms:
        raise ValueError("Load sample data or upload a CSV first.")
    base = {"database_url": "browser", "symbols": syms}
    if cfg.get("strategies"):
        base["strategies"] = [x for x in cfg["strategies"] if x in REGISTRY]
    for k in ("starting_equity", "risk_per_trade", "taker_fee", "slippage_bps", "max_daily_loss",
              "max_drawdown", "max_leverage", "max_consecutive_losses", "daily_cutoff_utc", "active_strategy"):
        if k in cfg and cfg[k] not in (None, ""):
            base[k] = cfg[k]
    return Settings(**base)


_FEAT_CACHE: dict = {}


def _features(s: Settings) -> dict:
    key = tuple((sym, len(DATA[sym]), str(DATA[sym].index[-1])) for sym in s.symbols)
    if _FEAT_CACHE.get("key") != key:
        _FEAT_CACHE.clear()
        _FEAT_CACHE["key"] = key
        _FEAT_CACHE["feats"] = add_cross_features(
            {sym: build(DATA[sym], _resample_1h(DATA[sym]), "15m", "1h") for sym in s.symbols})
    return _FEAT_CACHE["feats"]


def _curve(eq: pd.Series, points: int = 400) -> list:
    if len(eq) > points:
        eq = eq.iloc[np.linspace(0, len(eq) - 1, points).astype(int)]
    return [[str(t)[:16], round(float(v), 2)] for t, v in eq.items()]


def _clean(o):
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None if o != o else ("inf" if o > 0 else "-inf")
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.floating,)):
        return _clean(float(o))
    if isinstance(o, (np.integer,)):
        return int(o)
    return o


def run_compare(cfg_json: str) -> str:
    cfg = json.loads(cfg_json)
    s = _settings(cfg)
    feats = _features(s)
    raw = {sym: DATA[sym] for sym in s.symbols}
    rep = compare(s, feats, raw, {}, save_db=False, out_dir="/tmp/reports")
    curves = {}
    for name in s.strategies:
        r = run_backtest(feats, get_strategy(name), s)
        curves[name] = _curve(r.equity_curve)
    rep["curves"] = curves
    rep["data_source"] = dict(DATA_SOURCE)
    rep.pop("markdown", None)
    return json.dumps(_clean(rep), default=str)


def run_replay(cfg_json: str) -> str:
    """Full decision log for the last `days` of data with one strategy, for the step-by-step replay."""
    cfg = json.loads(cfg_json)
    s = _settings(cfg)
    days = int(cfg.get("days", 10))
    feats = _features(s)
    end = max(df.index[-1] for df in feats.values()) + pd.Timedelta("15min")
    start = end - pd.Timedelta(days=days)
    strat = get_strategy(s.active_strategy)
    r = run_backtest(feats, strat, s, start=start, record_decisions=True)
    candles = {}
    for sym in s.symbols:
        f = feats[sym][feats[sym].index >= start]
        candles[sym] = [[str(t)[:16], round(o, 6), round(h, 6), round(l, 6), round(c, 6),
                         None if pd.isna(e) else round(float(e), 6)]
                        for t, o, h, l, c, e in zip(f.index, f.open, f.high, f.low, f.close, f.ema50)]
    trades = []
    for t in r.trades.itertuples() if len(r.trades) else []:
        trades.append({"symbol": t.symbol, "side": t.side, "entry_time": str(t.entry_time)[:16],
                       "exit_time": str(t.exit_time)[:16], "entry": float(t.entry_price),
                       "exit": float(t.exit_price), "qty": float(t.qty), "net": float(t.net_pnl),
                       "fees": float(t.fees), "reason": t.exit_reason})
    dec = [{**d, "time": str(d["time"])[:16]} for d in r.decisions]
    out = {"strategy": f"{strat.name} v{strat.version}", "symbols": s.symbols, "start": str(start)[:16],
           "candles": candles, "trades": trades, "decisions": dec,
           "equity": [[str(t)[:16], round(float(v), 2)] for t, v in r.equity_curve.items()],
           "metrics": r.metrics, "risk_events": [{k: str(v) for k, v in e.items()} for e in r.risk_events],
           "starting_equity": s.starting_equity, "mc": monte_carlo_dd(r.trades, s) if len(r.trades) else {}}
    return json.dumps(_clean(out), default=str)


def run_walkforward(cfg_json: str) -> str:
    """Rolling walk-forward for one strategy (slow in the browser: about a minute per year of data)."""
    cfg = json.loads(cfg_json)
    s = _settings(cfg)
    feats = _features(s)
    w = walk_forward(s, feats, {}, cfg.get("strategy", "trend"), int(cfg.get("train_days", 90)),
                     int(cfg.get("test_days", 30)))
    sens = sensitivity(s, feats, {}, cfg.get("strategy", "trend"))
    return json.dumps(_clean({"walk_forward": w, "sensitivity": sens}), default=str)


def run_regimes(cfg_json: str) -> str:
    s = _settings(json.loads(cfg_json))
    return json.dumps(_clean(regime_report(_features(s))), default=str)


def run_tests() -> str:
    import contextlib
    import pytest
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = pytest.main(["-q", "-p", "no:cacheprovider", "--color=no", "-rs", "tests"])
    return json.dumps({"exit_code": int(code), "output": buf.getvalue()})
