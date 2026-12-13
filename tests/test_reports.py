"""Reports and CLI controls against a real PostgreSQL (needs TB_TEST_DATABASE_URL)."""
import json
import os
from datetime import timedelta

import psycopg
import pytest

from fakes import FakeClient

URL = os.environ.get("TB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TB_TEST_DATABASE_URL not set")


@pytest.fixture()
def s(monkeypatch):
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    monkeypatch.setenv("TB_DATABASE_URL", URL)
    from tradebot import config
    config.get_settings.cache_clear()
    return config.get_settings()


def run_paper(s, days=6):
    from tradebot import db
    from tradebot.paper import PaperTrader
    fake = FakeClient()
    t = fake.data["BTCUSDT"].index[1000].to_pydatetime()
    fake.now = t
    pt = PaperTrader(s, client=fake)
    pt.startup(now=t)
    with db.connect() as conn:   # store the candles the backtest comparison needs
        from fakes import _rows
        from synth import resample_1h
        for sym, df in fake.data.items():
            db.upsert_ohlcv(conn, sym, "15m", _rows(df.iloc[:1000 + days * 96 + 10]))
            db.upsert_ohlcv(conn, sym, "1h", _rows(resample_1h(df.iloc[:1000 + days * 96 + 10])))
    for _ in range(days * 96):
        t += timedelta(minutes=15)
        fake.now = t + timedelta(seconds=5)
        pt.step(now=fake.now)
    return pt


def test_paper_vs_backtest_matches_entries(s):
    from tradebot.reports import paper_vs_backtest
    run_paper(s)
    rep = paper_vs_backtest(s)
    r = rep["trend"]
    assert r["paper_trades"] > 0 and r["backtest_trades"] > 0
    # same code, same candles: most paper entries must have a matching backtest entry
    assert r["matched_entries_pct"] >= 70, r


def test_cli_controls_and_audit(s):
    from tradebot import db
    from tradebot.__main__ import main
    db.migrate()
    assert main(["kill", "--flatten"]) == 0
    assert main(["close", "btcusdt"]) == 0
    assert main(["pause", "trend"]) == 0
    assert main(["emergency"]) == 0
    with db.connect() as conn:
        assert db.get_state(conn, "trading_enabled") is False and db.get_state(conn, "flatten_request") is True
        assert db.get_state(conn, "close_request") == ["BTCUSDT"]
        assert db.get_state(conn, "paused_strategies") == ["trend"]
        assert conn.execute("SELECT count(*) n FROM audit_log").fetchone()["n"] == 4
    assert main(["health"]) == 1        # no trader heartbeat yet -> unhealthy


def test_emergency_shutdown_and_close_one_position_in_trader(s):
    from tradebot import db
    pt = run_paper(s, days=3)
    fake = pt.client
    # open a position by hand through the trader's own entry path
    from tradebot.strategies import Signal
    price = fake.last_price("ETHUSDT")
    sig = Signal("trend", "1.0", "LONG", price, price * 0.98, price * 1.04, "trend_up", "test", {})
    with db.connect() as conn:
        p = pt._enter(conn, "ETHUSDT", sig, 1.0, price, fake.now, None)
    assert p is not None and "ETHUSDT" in pt.positions
    with db.connect() as conn:
        db.set_state(conn, "close_request", ["ETHUSDT"])
    fake.now += timedelta(minutes=1)
    pt.step(now=fake.now)
    assert "ETHUSDT" not in pt.positions
    with db.connect() as conn:
        db.set_state(conn, "emergency_shutdown", True)
    fake.now += timedelta(minutes=1)
    pt.step(now=fake.now)
    assert pt.risk.state.halted and pt.positions == {}
    with db.connect() as conn:
        assert db.get_state(conn, "trading_enabled") is False


def test_acceptance_report_is_honest(s):
    from tradebot.reports import acceptance
    run_paper(s, days=2)
    md = acceptance(s)
    assert "| Paper trading | PARTIAL PASS |" in md and "| Execution | BLOCKED |" in md
    assert "| Live deployment | NOT STARTED |" in md
