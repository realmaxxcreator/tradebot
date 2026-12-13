"""Database access: migrations, upserts and loaders. All SQL is parameterized."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

import pandas as pd
import psycopg
from psycopg.rows import dict_row

from .config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@contextmanager
def connect(url: str | None = None) -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(url or get_settings().database_url, row_factory=dict_row)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def migrate(url: str | None = None) -> list[str]:
    applied: list[str] = []
    with connect(url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if f.name in done:
                continue
            conn.execute(f.read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
    return applied


# ---------------------------------------------------------------- market data
OHLCV_COLS = ["open_time", "close_time", "open", "high", "low", "close", "volume",
              "quote_volume", "trades", "taker_buy_base", "taker_buy_quote"]


def upsert_ohlcv(conn: psycopg.Connection, symbol: str, timeframe: str, rows: Iterable[dict]) -> int:
    sql = (
        "INSERT INTO ohlcv (symbol, timeframe, open_time, close_time, open, high, low, close,"
        " volume, quote_volume, trades, taker_buy_base, taker_buy_quote)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        " ON CONFLICT (symbol, timeframe, open_time) DO UPDATE SET"
        " close_time=EXCLUDED.close_time, open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,"
        " close=EXCLUDED.close, volume=EXCLUDED.volume, quote_volume=EXCLUDED.quote_volume,"
        " trades=EXCLUDED.trades, taker_buy_base=EXCLUDED.taker_buy_base,"
        " taker_buy_quote=EXCLUDED.taker_buy_quote, ingested_at=now()"
    )
    data = [(symbol, timeframe, *[r[c] for c in OHLCV_COLS]) for r in rows]
    if data:
        with conn.cursor() as cur:
            cur.executemany(sql, data)
    return len(data)


def upsert_funding(conn: psycopg.Connection, symbol: str, rows: Iterable[dict]) -> int:
    sql = (
        "INSERT INTO funding_rates (symbol, funding_time, funding_rate, mark_price)"
        " VALUES (%s,%s,%s,%s) ON CONFLICT (symbol, funding_time) DO NOTHING"
    )
    data = [(symbol, r["funding_time"], r["funding_rate"], r.get("mark_price")) for r in rows]
    if data:
        with conn.cursor() as cur:
            cur.executemany(sql, data)
    return len(data)


def latest_open_time(conn: psycopg.Connection, symbol: str, timeframe: str) -> datetime | None:
    row = conn.execute(
        "SELECT max(open_time) AS t FROM ohlcv WHERE symbol=%s AND timeframe=%s", (symbol, timeframe)
    ).fetchone()
    return row["t"] if row else None


def load_ohlcv(conn: psycopg.Connection, symbol: str, timeframe: str,
               start: datetime | None = None, end: datetime | None = None) -> pd.DataFrame:
    q = "SELECT * FROM ohlcv WHERE symbol=%s AND timeframe=%s"
    args: list = [symbol, timeframe]
    if start:
        q += " AND open_time >= %s"
        args.append(start)
    if end:
        q += " AND open_time < %s"
        args.append(end)
    q += " ORDER BY open_time"
    rows = conn.execute(q, args).fetchall()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ["open", "high", "low", "close", "volume", "quote_volume", "taker_buy_base", "taker_buy_quote"]:
        df[c] = df[c].astype(float)
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    return df.set_index("open_time")


def load_funding(conn: psycopg.Connection, symbol: str) -> pd.Series:
    rows = conn.execute(
        "SELECT funding_time, funding_rate FROM funding_rates WHERE symbol=%s ORDER BY funding_time",
        (symbol,),
    ).fetchall()
    if not rows:
        return pd.Series(dtype=float)
    s = pd.Series({pd.Timestamp(r["funding_time"]): float(r["funding_rate"]) for r in rows})
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


# ---------------------------------------------------------------- state
def set_state(conn: psycopg.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO system_state (key, value, updated_at) VALUES (%s, %s, now())"
        " ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
        (key, json.dumps(value, default=str)),
    )


def get_state(conn: psycopg.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM system_state WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else default


def log_risk_event(conn: psycopg.Connection, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO risk_events (kind, detail) VALUES (%s, %s)", (kind, json.dumps(detail, default=str))
    )


# ---------------------------------------------------------------- M2 data loaders
def _frame(rows, ts_col: str) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df[ts_col] = pd.to_datetime(df[ts_col], utc=True)
    for c in df.columns:
        if c not in (ts_col, "symbol", "side", "source", "levels"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.set_index(ts_col).sort_index()


def load_derivatives(conn, symbol: str, start=None) -> dict:
    """Everything derivatives_features() can use for one symbol (empty frames when not collected)."""
    w, a = ("AND {c} >= %s", [symbol, start]) if start is not None else ("", [symbol])
    q = lambda sql, c: conn.execute(sql.format(w=w.format(c=c)), a).fetchall()  # noqa: E731
    oi = _frame(q("SELECT ts, oi FROM open_interest WHERE symbol=%s {w} ORDER BY ts", "ts"), "ts")
    of = _frame(q("SELECT minute, buy_qty, sell_qty, large_qty FROM orderflow_1m WHERE symbol=%s {w} ORDER BY minute",
                  "minute"), "minute")
    bk = _frame(q("SELECT ts, imbalance, imbalance_5, spread_bps FROM book_snapshots WHERE symbol=%s {w} ORDER BY ts",
                  "ts"), "ts")
    lq = _frame(q("SELECT ts, side, notional FROM liquidations WHERE symbol=%s {w} ORDER BY ts", "ts"), "ts")
    return {"funding": load_funding(conn, symbol), "oi": oi["oi"] if len(oi) else None,
            "orderflow": of if len(of) else None, "book": bk if len(bk) else None, "liq": lq if len(lq) else None}
