"""Integration tests against a real PostgreSQL (set TB_TEST_DATABASE_URL), with a FAKE exchange.
These do not prove real Binance connectivity; that is checked on the VPS with `download`."""
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import psycopg
import pytest

from synth import make_ohlcv, resample_1h
from fakes import FakeClient, _rows

URL = os.environ.get("TB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TB_TEST_DATABASE_URL not set")
UTC = timezone.utc


@pytest.fixture()
def settings(monkeypatch):
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    monkeypatch.setenv("TB_DATABASE_URL", URL)
    from tradebot import config
    config.get_settings.cache_clear()
    return config.get_settings()


def test_migrations_are_idempotent(settings):
    from tradebot import db
    assert db.migrate() == ["001_init.sql", "002_execution_data_ml.sql"]
    assert db.migrate() == []


def test_ohlcv_upsert_is_duplicate_safe(settings):
    from tradebot import db
    db.migrate()
    df = make_ohlcv(50)
    with db.connect() as conn:
        db.upsert_ohlcv(conn, "BTCUSDT", "15m", _rows(df))
        db.upsert_ohlcv(conn, "BTCUSDT", "15m", _rows(df))  # replay
        n = conn.execute("SELECT count(*) AS n FROM ohlcv").fetchone()["n"]
        loaded = db.load_ohlcv(conn, "BTCUSDT", "15m")
    assert n == 50
    assert loaded.close.iloc[-1] == pytest.approx(df.close.iloc[-1])


def test_one_open_position_per_symbol_enforced_by_db(settings):
    from tradebot import db
    db.migrate()
    ins = ("INSERT INTO paper_positions (symbol, side, strategy, qty, entry_price, stop_price, entry_time,"
           " entry_fee) VALUES ('BTCUSDT','LONG','t',1,100,99,now(),0)")
    with db.connect() as conn:
        conn.execute(ins)
    with pytest.raises(psycopg.errors.UniqueViolation):
        with db.connect() as conn:
            conn.execute(ins)


def test_paper_trader_runs_recovers_and_flattens(settings):
    from tradebot import db
    from tradebot.paper import PaperTrader

    fake = FakeClient()
    start = fake.data["BTCUSDT"].index[1000].to_pydatetime()
    fake.now = start
    s = settings.model_copy(update={"poll_seconds": 15})
    pt = PaperTrader(s, client=fake)
    pt.startup(now=start)

    # step every 15 minutes, 5 seconds after each candle close, for ~6 days
    t = start
    for _ in range(600):
        t += timedelta(minutes=15)
        fake.now = t + timedelta(seconds=5)
        pt.step(now=fake.now)

    with db.connect() as conn:
        n_sig = conn.execute("SELECT count(*) AS n FROM signals").fetchone()["n"]
        closed = conn.execute("SELECT * FROM paper_positions WHERE status='CLOSED'").fetchall()
        hb = db.get_state(conn, "heartbeat")
    assert n_sig > 0 and hb is not None
    assert len(closed) > 0, "expected at least one simulated trade over 6 days"
    for c in closed:  # intraday rule: never held across 00:00 UTC
        assert c["exit_time"].date() == c["entry_time"].date()

    # --- crash + restart: state comes back from the DB
    equity_before = pt.risk.state.equity
    open_before = set(pt.positions)
    pt2 = PaperTrader(s, client=fake)
    pt2.startup(now=fake.now)
    assert pt2.risk.state.equity == pytest.approx(equity_before)
    assert set(pt2.positions) == open_before

    # --- replaying the same candle must not create a duplicate signal
    with db.connect() as conn:
        before = conn.execute("SELECT count(*) AS n FROM signals").fetchone()["n"]
    pt2.last_bar = {}
    pt2.step(now=fake.now)
    with db.connect() as conn:
        after = conn.execute("SELECT count(*) AS n FROM signals").fetchone()["n"]
    assert after == before

    # --- kill switch + flatten closes everything and blocks entries
    with db.connect() as conn:
        db.set_state(conn, "trading_enabled", False)
        db.set_state(conn, "flatten_request", True)
    fake.now += timedelta(minutes=15)
    pt2.step(now=fake.now)
    assert pt2.positions == {}
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM paper_positions WHERE status='OPEN'").fetchone()["n"] == 0


def test_stale_data_blocks_entries(settings):
    from tradebot.paper import PaperTrader
    fake = FakeClient()
    t = fake.data["BTCUSDT"].index[1200].to_pydatetime()
    fake.now = t
    pt = PaperTrader(settings, client=fake)
    pt.startup(now=t)
    # Data older than the staleness limit: the entry must be rejected.
    d = pt.risk.evaluate(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_000,
                         now=t.replace(hour=12), open_exposure=[], data_age_s=10_000)
    assert not d.approved and "stale" in d.reason


class PagingClient:
    """Honours startTime/endTime/limit like Binance, to test pagination and resume."""

    def __init__(self, df):
        self.df = df
        self.calls = 0

    def klines(self, symbol, interval, start_ms=None, end_ms=None, limit=1500):
        self.calls += 1
        d = self.df
        if start_ms is not None:
            d = d[d.index >= pd.Timestamp(start_ms, unit="ms", tz="UTC")]
        if end_ms is not None:
            d = d[d.index <= pd.Timestamp(end_ms, unit="ms", tz="UTC")]
        return _rows(d.head(limit))


def test_backfill_paginates_and_resumes(settings):
    from tradebot import db
    from tradebot.data.downloader import backfill_klines, check_quality
    db.migrate()
    df = make_ohlcv(4000, seed=30, start="2025-03-01")
    c = PagingClient(df)
    end = df.index[2500].to_pydatetime()
    n1 = backfill_klines(c, "BTCUSDT", "15m", df.index[0].to_pydatetime(), end)
    assert n1 == 2501 and c.calls >= 2          # needed more than one page
    end2 = df.index[-1].to_pydatetime() + timedelta(minutes=15)
    n2 = backfill_klines(c, "BTCUSDT", "15m", df.index[0].to_pydatetime(), end2)  # resume, not restart
    assert n2 == 4000 - 2501
    assert check_quality("BTCUSDT", "15m") == []
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM ohlcv").fetchone()["n"] == 4000
        assert conn.execute("SELECT status FROM ingestion_runs ORDER BY id DESC LIMIT 1").fetchone()["status"] == "ok"
