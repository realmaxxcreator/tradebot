"""M2 collector: aggregation logic (unit) and a real WebSocket round trip against a local server."""
import asyncio
import json
import os
from datetime import datetime, timezone

import psycopg
import pytest

from tradebot.data.collector import (Collector, TradeAggregator, book_metrics, liquidation_row, premium_row)

UTC = timezone.utc
T0 = 1_767_225_600_000  # 2026-01-01 00:00 UTC in ms


def agg(a, q, p, m, t=T0):
    return {"e": "aggTrade", "s": "BTCUSDT", "a": a, "p": str(p), "q": str(q), "f": a * 10, "l": a * 10, "T": t, "m": m}


def test_trade_aggregator_splits_aggressor_side_and_detects_gaps():
    ta = TradeAggregator({"BTCUSDT": 1.0})
    ta.add(agg(1, 0.5, 100, m=False))   # buyer aggressor
    ta.add(agg(2, 2.0, 101, m=True))    # seller aggressor, large
    ta.add(agg(2, 9.0, 101, m=True))    # duplicate id after reconnect: ignored
    ta.add(agg(5, 0.1, 102, m=False))   # ids 3-4 missing
    rows = ta.flush(datetime(2026, 1, 1, 0, 1, tzinfo=UTC))
    sym, minute, trades, buy, sell, bn, sn, large, mx, vwap, first, last = rows[0]
    assert (buy, sell, large, mx) == (pytest.approx(0.6), 2.0, 2.0, 2.0)
    assert vwap == pytest.approx((0.5 * 100 + 2 * 101 + 0.1 * 102) / 2.6)
    assert ta.gaps == [{"symbol": "BTCUSDT", "issue": "aggtrade_gap", "missing": 2, "after": 2}]


def test_unfinished_minute_is_not_flushed():
    ta = TradeAggregator()
    ta.add(agg(1, 1, 100, False, t=T0 + 30_000))
    assert ta.flush(datetime(2026, 1, 1, 0, 0, 45, tzinfo=UTC)) == []
    assert len(ta.flush(datetime(2026, 1, 1, 0, 1, 1, tzinfo=UTC))) == 1


def test_book_metrics_and_crossed_book():
    m = book_metrics({"b": [["100", "3"], ["99", "1"]], "a": [["101", "1"], ["102", "1"]], "u": 7})
    assert m["spread_bps"] == pytest.approx(1 / 100.5 * 1e4) and m["imbalance"] == pytest.approx(1 / 3)
    assert book_metrics({"b": [["101", "1"]], "a": [["100", "1"]]}) is None


def test_premium_and_liquidation_parsing():
    r = premium_row({"e": "markPriceUpdate", "E": T0, "s": "BTCUSDT", "p": "100.5", "i": "100", "r": "0.0001", "T": T0})
    assert r[2] == 100.5 and r[4] == 0.0001 and r[6] == pytest.approx(50.0)
    l = liquidation_row({"e": "forceOrder", "o": {"s": "ETHUSDT", "S": "SELL", "q": "2", "z": "2", "ap": "3000", "T": T0}})
    assert l[2] == "SELL" and l[5] == 6000


URL = os.environ.get("TB_TEST_DATABASE_URL")


@pytest.mark.skipif(not URL, reason="TB_TEST_DATABASE_URL not set")
def test_websocket_round_trip_reconnect_and_persist(monkeypatch):
    from websockets.asyncio.server import serve
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    monkeypatch.setenv("TB_DATABASE_URL", URL)
    from tradebot import config, db
    config.get_settings.cache_clear()
    s = config.get_settings()
    db.migrate()
    paths, now_ms = [], int(datetime.now(UTC).timestamp() * 1000) - 120_000

    async def handler(ws):
        path = ws.request.path
        paths.append(path)
        if path.startswith("/public"):
            for u in (10, 11, 13):   # 12 missing -> sequence break
                await ws.send(json.dumps({"stream": "btcusdt@depth20@500ms", "data": {
                    "e": "depthUpdate", "E": now_ms, "s": "BTCUSDT", "U": u, "u": u, "pu": u - 1,
                    "b": [["100", "2"]], "a": [["100.1", "1"]]}}))
        else:
            for a in range(1, 4):
                await ws.send(json.dumps({"stream": "btcusdt@aggTrade", "data": agg(a, 0.5, 100, a % 2 == 0, now_ms)}))
            await ws.send(json.dumps({"stream": "btcusdt@markPrice@1s", "data": {
                "e": "markPriceUpdate", "E": now_ms, "s": "BTCUSDT", "p": "100.2", "i": "100", "r": "0.0001", "T": now_ms}}))
            await ws.send(json.dumps({"stream": "btcusdt@forceOrder", "data": {"e": "forceOrder", "o": {
                "s": "BTCUSDT", "S": "BUY", "q": "1", "z": "1", "ap": "100", "T": now_ms}}}))
        await asyncio.sleep(0.2)   # then the server drops the connection -> client must reconnect

    class Rest:
        def _get(self, path, params):
            if "openInterest" in path:
                return {"symbol": params["symbol"], "openInterest": "1234.5", "time": now_ms}
            return [{"longShortRatio": "1.5", "longAccount": "0.6", "shortAccount": "0.4", "timestamp": now_ms}]

    async def main():
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            col = Collector(s, ws_url=f"ws://127.0.0.1:{port}", rest=Rest())
            col.book_every_s = 0
            await col.run(seconds=3.0, flush_every=0.3, rest_every=0.5)
            return col

    col = asyncio.run(main())
    assert any(p.startswith("/public/stream?streams=btcusdt@depth20") for p in paths)
    assert any(p.startswith("/market/stream?streams=btcusdt@aggTrade") for p in paths)
    assert col.reconnects["public"] >= 1 and col.reconnects["market"] >= 1
    with db.connect() as conn:
        n = {t: conn.execute(f"SELECT count(*) n FROM {t}").fetchone()["n"] for t in
             ("orderflow_1m", "book_snapshots", "premium_index", "liquidations", "open_interest", "positioning_stats")}
        issues = {r["issue"] for r in conn.execute("SELECT issue FROM data_quality_log").fetchall()}
        hb = db.get_state(conn, "collector_heartbeat")
    assert all(v >= 1 for v in n.values()), n
    assert {"depth_sequence_break", "ws_reconnect"} <= issues
    assert hb and "reconnects" in hb
