"""Testnet execution engine against a fake Binance exchange (needs TB_TEST_DATABASE_URL).
These prove the order logic; they do not prove connectivity to the real testnet."""
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from fakes import FakeBinance, FakeClient
from tradebot.execution import orders as O

URL = os.environ.get("TB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TB_TEST_DATABASE_URL not set")
UTC = timezone.utc
KEY, SECRET = "testkey123456", "testsecret123456"


@pytest.fixture()
def env(monkeypatch):
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    monkeypatch.setenv("TB_DATABASE_URL", URL)
    monkeypatch.setenv("TB_MODE", "testnet")
    monkeypatch.setenv("TB_TESTNET_API_KEY", KEY)
    monkeypatch.setenv("TB_TESTNET_API_SECRET", SECRET)
    monkeypatch.setenv("TB_ORDER_FILL_TIMEOUT_S", "0.2")
    from tradebot import config
    config.get_settings.cache_clear()
    s = config.get_settings()
    market = FakeClient()
    market.now = market.data["BTCUSDT"].index[1500].to_pydatetime()
    ex = FakeBinance(SECRET, {"BTCUSDT": 50_000.0, "ETHUSDT": 3_000.0})
    return s, market, ex


def make(s, market, ex):
    from tradebot.execution.signed import SignedClient
    from tradebot.paper import make_testnet_trader
    signed = SignedClient(s.binance_base_url, KEY, SECRET, transport=ex.transport())
    t = make_testnet_trader(s, client=market, signed=signed)
    t.broker.sleep = lambda x: None
    return t


def sig(direction="LONG", stop=49_000.0, target=52_000.0):
    from tradebot.strategies import Signal
    return Signal("trend", "1.0", direction, 50_000.0, stop, target, "trend_up", "test", {})


def enter(t, s_=None, qty=0.02):
    from tradebot import db
    now = datetime.now(UTC)
    with db.connect() as conn:
        return t._enter(conn, "BTCUSDT", s_ or sig(), qty, 50_000.0, now, None), now


def test_testnet_config_refuses_live_and_mainnet(monkeypatch):
    from tradebot.config import Settings
    with pytest.raises(ValueError):
        Settings(mode="live")
    with pytest.raises(ValueError):
        Settings(mode="testnet", binance_base_url="https://fapi.binance.com")
    assert Settings(mode="testnet").binance_base_url == "https://demo-fapi.binance.com"


def test_state_machine_rejects_illegal_transitions(env):
    from tradebot import db
    db.migrate()
    book = O.OrderBook(db.connect, "testnet")
    o = book.create(purpose="entry", symbol="BTCUSDT", side="BUY", type="MARKET", qty=1)
    with pytest.raises(O.IllegalTransition):
        book.move(o, O.FILLED)            # CREATED cannot jump to FILLED
    book.move(o, O.RISK_APPROVED)
    book.move(o, O.SUBMITTED)
    book.move(o, O.FILLED, filled_qty=1)
    with pytest.raises(O.IllegalTransition):
        book.move(o, O.CANCELLED)         # terminal
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) n FROM order_events WHERE client_order_id=%s",
                            (o.client_order_id,)).fetchone()["n"] == 4


def test_startup_sets_account_and_reconciles(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    assert t.reconciliation == "ok"
    assert ex.leverage == {"BTCUSDT": 2, "ETHUSDT": 2} and ex.margin["BTCUSDT"] == "ISOLATED"


def test_hedge_mode_blocks_entries(env):
    s, market, ex = env
    ex.dual = True
    t = make(s, market, ex)
    t.startup(now=market.now)
    assert "hedge mode" in t.reconciliation


def test_entry_places_exchange_side_stop_and_target_then_stop_fills(env):
    from tradebot import db
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    p, now = enter(t)
    assert p is not None and ex.pos["BTCUSDT"][0] == pytest.approx(0.02)
    algos = {a["orderType"]: a for a in ex.algos.values()}
    assert float(algos["STOP_MARKET"]["triggerPrice"]) == 49_000.0 and algos["STOP_MARKET"]["closePosition"] == "true"
    assert float(algos["TAKE_PROFIT_MARKET"]["triggerPrice"]) == 52_000.0
    # still open: check returns nothing
    assert t.broker.check(t, p, {"price": 50_000.0}, now) is None
    # mark price hits the stop on the exchange
    ex.trigger("BTCUSDT", "STOP_MARKET")
    res = t.broker.check(t, p, {"price": 49_000.0}, now)
    assert res["reason"] == "stop" and res["exit_price"] == pytest.approx(49_000.0)
    t._finalize(p, res, now + timedelta(minutes=5))
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM paper_positions WHERE id=%s", (p.id,)).fetchone()
    assert row["status"] == "CLOSED" and float(row["net_pnl"]) < -20   # -0.02 * 1000 minus fees
    assert all(a["algoStatus"] != "NEW" for a in ex.algos.values())   # target cancelled


def test_unknown_outcome_is_reconciled_not_resent(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    ex.timeout_after_exec = True
    p, _ = enter(t)
    entries = [o for o in ex.orders.values()]
    assert p is not None and len(entries) == 1          # exactly one order reached the exchange
    assert ex.pos["BTCUSDT"][0] == pytest.approx(0.02)
    from tradebot import db
    with db.connect() as conn:
        st = [r["to_status"] for r in conn.execute(
            "SELECT to_status FROM order_events e JOIN orders o USING (client_order_id) WHERE o.purpose='entry'"
            " ORDER BY e.id").fetchall()]
    assert st == ["CREATED", "RISK_APPROVED", "SUBMITTED", "UNKNOWN", "FILLED"]


def test_order_that_never_arrived_is_rejected_and_no_position(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    ex.timeout_before_exec = True
    p, _ = enter(t)
    assert p is None and ex.pos.get("BTCUSDT", [0])[0] == 0 and not ex.orders


def test_partial_fill_keeps_filled_part_and_cancels_rest(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    ex.partial_next = True
    p, _ = enter(t, qty=0.02)
    assert p.qty == pytest.approx(0.01) and ex.pos["BTCUSDT"][0] == pytest.approx(0.01)
    assert list(ex.orders.values())[0]["status"] == "CANCELED"


def test_manual_close_cancels_protection_and_flattens(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    p, now = enter(t)
    t._exit(p, 50_100.0, now, "manual_close")
    assert ex.pos["BTCUSDT"][0] == 0 and "BTCUSDT" not in t.positions
    assert all(a["algoStatus"] == "CANCELED" for a in ex.algos.values())


def test_restart_reconciliation_cases(env):
    from tradebot import db
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    p, now = enter(t)
    # while the bot is down: stop fires on the exchange
    ex.trigger("BTCUSDT", "STOP_MARKET")
    # an unknown position also appears on ETH
    ex.pos["ETHUSDT"] = [-1.0, 3000.0]
    t2 = make(s, market, ex)
    t2.startup(now=market.now)
    with db.connect() as conn:
        row = conn.execute("SELECT status, exit_reason FROM paper_positions WHERE id=%s", (p.id,)).fetchone()
    assert row["status"] == "CLOSED" and row["exit_reason"].startswith("closed_while_offline")
    assert ex.pos["ETHUSDT"][0] == 0                      # orphan flattened
    assert any("unknown exchange position" in m for m in t2.alerter.outbox)
    assert t2.reconciliation == "ok"


def test_missing_stop_is_restored_on_restart(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    p, _ = enter(t)
    for a in ex.algos.values():
        a["algoStatus"] = "CANCELED"                     # someone cancelled the protection
    t2 = make(s, market, ex)
    t2.startup(now=market.now)
    assert any(a["orderType"] == "STOP_MARKET" and a["algoStatus"] == "NEW" for a in ex.algos.values())
    assert "BTCUSDT" in t2.positions and t2.reconciliation == "ok"


def test_every_private_request_is_signed(env):
    s, market, ex = env
    t = make(s, market, ex)
    t.startup(now=market.now)
    enter(t)
    private = [c for c in ex.calls if c[1] != "/fapi/v1/time"]
    assert private and all("signature" in c[2] and "timestamp" in c[2] for c in private)
