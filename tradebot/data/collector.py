"""M2 advanced market data collector (runs as its own service).

WebSocket streams (Binance routes USD-M streams by path since 2026):
  /public : <sym>@depth20@500ms              -> book_snapshots (sampled every 10 s)
  /market : <sym>@aggTrade                   -> orderflow_1m (1-minute buy/sell aggressor bars)
            <sym>@markPrice@1s               -> premium_index (mark, index, funding, basis; every 60 s)
            <sym>@forceOrder                 -> liquidations
REST pollers:
  /fapi/v1/openInterest                      -> open_interest (every 60 s)
  /futures/data/globalLongShortAccountRatio  -> positioning_stats (every 5 min)
Backfill:
  /futures/data/openInterestHist and the long/short history (Binance keeps about 30 days)

Data quality: aggregate-trade id gaps, depth update-sequence breaks, stale streams and reconnects
are written to data_quality_log; a heartbeat with per-stream age goes to system_state.

Raw trades are not stored (BTC alone produces millions a day); 1-minute order-flow bars keep the
information the features use. The partial-depth stream gives a consistent top-20 snapshot each
push, so no local order-book reconstruction is needed for these features; sequence breaks are
still detected and logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .. import db
from ..config import MAINNET_REST, MAINNET_WS, Settings
from .binance import BinanceClient, to_dt, to_ms

log = logging.getLogger("collector")

LARGE_TRADE_QTY = {"BTCUSDT": 1.0, "ETHUSDT": 20.0}


def _minute(ms: int) -> datetime:
    return to_dt(ms - ms % 60_000)


# ------------------------------------------------------------------ pure aggregators (unit-tested)
class TradeAggregator:
    def __init__(self, large_qty: dict[str, float] | None = None):
        self.large = large_qty or LARGE_TRADE_QTY
        self.bars: dict[tuple, dict] = {}
        self.last_id: dict[str, int] = {}
        self.gaps: list[dict] = []

    def add(self, msg: dict) -> None:
        sym, aid = msg["s"], int(msg["a"])
        prev = self.last_id.get(sym)
        if prev is not None and aid > prev + 1:
            self.gaps.append({"symbol": sym, "issue": "aggtrade_gap", "missing": aid - prev - 1, "after": prev})
        if prev is not None and aid <= prev:
            return  # duplicate / replay after reconnect
        self.last_id[sym] = aid
        q, p = float(msg["q"]), float(msg["p"])
        k = (sym, _minute(int(msg["T"])))
        b = self.bars.setdefault(k, {"trades": 0, "buy_qty": 0.0, "sell_qty": 0.0, "buy_notional": 0.0,
                                     "sell_notional": 0.0, "large_qty": 0.0, "max_trade_qty": 0.0, "pq": 0.0,
                                     "first": aid, "last": aid})
        b["trades"] += int(msg.get("l", aid)) - int(msg.get("f", aid)) + 1
        if msg["m"]:      # buyer is the maker -> the aggressor sold
            b["sell_qty"] += q
            b["sell_notional"] += q * p
        else:
            b["buy_qty"] += q
            b["buy_notional"] += q * p
        if q >= self.large.get(sym, float("inf")):
            b["large_qty"] += q
        b["max_trade_qty"] = max(b["max_trade_qty"], q)
        b["pq"] += p * q
        b["last"] = aid

    def flush(self, now: datetime, force: bool = False) -> list[tuple]:
        cutoff = now.replace(second=0, microsecond=0)
        out = []
        for k in sorted(list(self.bars)):
            sym, minute = k
            if force or minute < cutoff:
                b = self.bars.pop(k)
                vol = b["buy_qty"] + b["sell_qty"]
                out.append((sym, minute, b["trades"], b["buy_qty"], b["sell_qty"], b["buy_notional"],
                            b["sell_notional"], b["large_qty"], b["max_trade_qty"], b["pq"] / vol if vol else None,
                            b["first"], b["last"]))
        return out


def book_metrics(msg: dict) -> dict | None:
    bids = [(float(p), float(q)) for p, q in msg.get("b", []) if float(q) > 0]
    asks = [(float(p), float(q)) for p, q in msg.get("a", []) if float(q) > 0]
    if not bids or not asks:
        return None
    bb, ba = bids[0][0], asks[0][0]
    if bb >= ba:
        return None  # crossed book: invalid snapshot
    mid = (bb + ba) / 2
    bd, ad = sum(q for _, q in bids), sum(q for _, q in asks)
    b5, a5 = sum(q for _, q in bids[:5]), sum(q for _, q in asks[:5])
    return {"best_bid": bb, "best_ask": ba, "spread_bps": (ba - bb) / mid * 1e4, "bid_depth": bd, "ask_depth": ad,
            "imbalance": (bd - ad) / (bd + ad), "imbalance_5": (b5 - a5) / (b5 + a5) if b5 + a5 else 0.0,
            "levels": {"b": bids[:20], "a": asks[:20]}, "last_update_id": int(msg.get("u", 0))}


def premium_row(msg: dict) -> tuple:
    mark, idx = float(msg["p"]), float(msg["i"]) if msg.get("i") else None
    basis = (mark - idx) / idx * 1e4 if idx else None
    return (msg["s"], to_dt(int(msg["E"])), mark, idx, float(msg["r"]) if msg.get("r") not in (None, "") else None,
            to_dt(int(msg["T"])) if msg.get("T") else None, basis)


def liquidation_row(msg: dict) -> tuple:
    o = msg["o"]
    qty = float(o.get("z") or o.get("q"))
    price = float(o.get("ap") or o.get("p"))
    return (o["s"], to_dt(int(o["T"])), o["S"], qty, price, qty * price)


# ------------------------------------------------------------------ the service
class Collector:
    def __init__(self, s: Settings, ws_url: str = MAINNET_WS, rest_url: str = MAINNET_REST,
                 routed: bool = True, connect=None, rest: BinanceClient | None = None):
        self.s = s
        self.ws_url, self.routed = ws_url.rstrip("/"), routed
        self.rest = rest or BinanceClient(rest_url)
        self.trades = TradeAggregator()
        self.book_rows: list[tuple] = []
        self.prem_rows: list[tuple] = []
        self.liq_rows: list[tuple] = []
        self.last_book: dict[str, float] = {}
        self.last_prem: dict[str, float] = {}
        self.last_u: dict[str, int] = {}
        self.stream_seen: dict[str, float] = {}
        self.reconnects: dict[str, int] = defaultdict(int)
        self.dq: list[dict] = []
        self.book_every_s, self.prem_every_s = 10, 60
        self._connect = connect
        self.stop = asyncio.Event()

    def urls(self) -> dict[str, str]:
        syms = [x.lower() for x in self.s.symbols]
        public = "/".join(f"{x}@depth20@500ms" for x in syms)
        market = "/".join(f"{x}@aggTrade/{x}@markPrice@1s/{x}@forceOrder" for x in syms)
        if self.routed:
            return {"public": f"{self.ws_url}/public/stream?streams={public}",
                    "market": f"{self.ws_url}/market/stream?streams={market}"}
        return {"all": f"{self.ws_url}/stream?streams={public}/{market}"}

    # ---- message handling
    def handle(self, raw: str | bytes) -> None:
        env = json.loads(raw)
        data, stream = env.get("data", env), env.get("stream", "")
        now = time.time()
        self.stream_seen[stream or data.get("e", "?")] = now
        e = data.get("e")
        if e == "aggTrade":
            self.trades.add(data)
        elif e == "depthUpdate":
            sym = data["s"]
            pu, u = data.get("pu"), data.get("u")
            if sym in self.last_u and pu is not None and pu != self.last_u[sym]:
                self.dq.append({"symbol": sym, "issue": "depth_sequence_break", "expected": self.last_u[sym], "got": pu})
            if u is not None:
                self.last_u[sym] = u
            if now - self.last_book.get(sym, 0) >= self.book_every_s:
                m = book_metrics(data)
                if m:
                    self.book_rows.append((sym, to_dt(int(data.get("E") or now * 1000)), m["best_bid"], m["best_ask"],
                                           m["spread_bps"], m["bid_depth"], m["ask_depth"], m["imbalance"],
                                           m["imbalance_5"], json.dumps(m["levels"]), m["last_update_id"]))
                    self.last_book[sym] = now
                else:
                    self.dq.append({"symbol": sym, "issue": "invalid_book_snapshot"})
        elif e == "markPriceUpdate":
            if now - self.last_prem.get(data["s"], 0) >= self.prem_every_s:
                self.prem_rows.append(premium_row(data))
                self.last_prem[data["s"]] = now
        elif e == "forceOrder":
            self.liq_rows.append(liquidation_row(data))

    # ---- persistence
    def flush(self, now: datetime | None = None, force: bool = False) -> dict:
        now = now or datetime.now(timezone.utc)
        bars = self.trades.flush(now, force)
        dq = self.trades.gaps + self.dq
        self.trades.gaps, self.dq = [], []
        counts = {"orderflow": len(bars), "book": len(self.book_rows), "premium": len(self.prem_rows),
                  "liq": len(self.liq_rows), "dq": len(dq)}
        with db.connect() as conn, conn.cursor() as cur:
            if bars:
                cur.executemany(
                    "INSERT INTO orderflow_1m (symbol, minute, trades, buy_qty, sell_qty, buy_notional, sell_notional,"
                    " large_qty, max_trade_qty, vwap, first_trade_id, last_trade_id)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (symbol, minute) DO UPDATE SET"
                    " trades=orderflow_1m.trades+EXCLUDED.trades, buy_qty=orderflow_1m.buy_qty+EXCLUDED.buy_qty,"
                    " sell_qty=orderflow_1m.sell_qty+EXCLUDED.sell_qty,"
                    " buy_notional=orderflow_1m.buy_notional+EXCLUDED.buy_notional,"
                    " sell_notional=orderflow_1m.sell_notional+EXCLUDED.sell_notional,"
                    " large_qty=orderflow_1m.large_qty+EXCLUDED.large_qty,"
                    " max_trade_qty=GREATEST(orderflow_1m.max_trade_qty, EXCLUDED.max_trade_qty),"
                    " last_trade_id=EXCLUDED.last_trade_id", bars)
            if self.book_rows:
                cur.executemany(
                    "INSERT INTO book_snapshots (symbol, ts, best_bid, best_ask, spread_bps, bid_depth, ask_depth,"
                    " imbalance, imbalance_5, levels, last_update_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT DO NOTHING", self.book_rows)
            if self.prem_rows:
                cur.executemany(
                    "INSERT INTO premium_index (symbol, ts, mark_price, index_price, funding_rate, next_funding_time,"
                    " basis_bps) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", self.prem_rows)
            if self.liq_rows:
                cur.executemany("INSERT INTO liquidations (symbol, ts, side, qty, price, notional)"
                                " VALUES (%s,%s,%s,%s,%s,%s)", self.liq_rows)
            for d in dq:
                cur.execute("INSERT INTO data_quality_log (symbol, timeframe, issue, detail) VALUES (%s,'stream',%s,%s)",
                            (d.get("symbol", "?"), d["issue"], json.dumps(d, default=str)))
            ages = {k: round(time.time() - v, 1) for k, v in self.stream_seen.items()}
            db.set_state(conn, "collector_heartbeat", {"ts": now.isoformat(), "stream_age_s": ages,
                                                       "reconnects": dict(self.reconnects)})
        self.book_rows, self.prem_rows, self.liq_rows = [], [], []
        return counts

    def poll_rest(self, now: datetime | None = None, positioning: bool = True) -> None:
        now = now or datetime.now(timezone.utc)
        with db.connect() as conn:
            for sym in self.s.symbols:
                try:
                    oi = self.rest._get("/fapi/v1/openInterest", {"symbol": sym})
                    conn.execute("INSERT INTO open_interest (symbol, ts, oi, source) VALUES (%s,%s,%s,'live')"
                                 " ON CONFLICT DO NOTHING", (sym, to_dt(int(oi["time"])), float(oi["openInterest"])))
                    if positioning:
                        rows = self.rest._get("/futures/data/globalLongShortAccountRatio",
                                              {"symbol": sym, "period": "5m", "limit": 1})
                        for r in rows:
                            conn.execute(
                                "INSERT INTO positioning_stats (symbol, ts, long_short_ratio, long_account, short_account)"
                                " VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                                (sym, to_dt(int(r["timestamp"])), float(r["longShortRatio"]),
                                 float(r["longAccount"]), float(r["shortAccount"])))
                except Exception as e:
                    log.warning("REST poll %s failed: %s", sym, e)
                    conn.execute("INSERT INTO data_quality_log (symbol, timeframe, issue, detail)"
                                 " VALUES (%s,'rest','poll_failed',%s)", (sym, json.dumps({"error": str(e)[:200]})))

    # ---- async loop
    async def _stream(self, name: str, url: str) -> None:
        import websockets
        connect = self._connect or websockets.connect
        delay = 1.0
        while not self.stop.is_set():
            try:
                async with connect(url, ping_interval=20, ping_timeout=20, max_size=2 ** 22) as ws:
                    log.info("connected %s", name)
                    delay = 1.0
                    async for raw in ws:
                        self.handle(raw)
                        if self.stop.is_set():
                            break
            except Exception as e:
                log.warning("stream %s disconnected: %s", name, e)
            if self.stop.is_set():
                break
            self.reconnects[name] += 1
            self.dq.append({"symbol": "*", "issue": "ws_reconnect", "stream": name})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def _housekeeping(self, flush_every: float = 5.0, rest_every: float = 60.0) -> None:
        last_rest, n = 0.0, 0
        while not self.stop.is_set():
            await asyncio.sleep(flush_every)
            for k, t in self.stream_seen.items():
                if time.time() - t > 60:
                    self.dq.append({"symbol": "*", "issue": "stale_stream", "stream": k, "age_s": round(time.time() - t)})
            await asyncio.to_thread(self.flush)
            if time.time() - last_rest >= rest_every:
                n += 1
                await asyncio.to_thread(self.poll_rest, None, n % 5 == 1)
                last_rest = time.time()

    async def run(self, seconds: float | None = None, flush_every: float = 5.0, rest_every: float = 60.0) -> None:
        tasks = [asyncio.create_task(self._stream(n, u)) for n, u in self.urls().items()]
        tasks.append(asyncio.create_task(self._housekeeping(flush_every, rest_every)))
        try:
            if seconds is None:
                await asyncio.gather(*tasks)
            else:
                await asyncio.sleep(seconds)
        finally:
            self.stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.to_thread(self.flush, None, True)


def backfill_derivatives(s: Settings, days: int = 30, rest: BinanceClient | None = None) -> dict:
    """Open interest and long/short history at 5-minute resolution (Binance keeps ~30 days)."""
    rest = rest or BinanceClient(MAINNET_REST)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=min(days, 30))
    out = {}
    with db.connect() as conn:
        for sym in s.symbols:
            n, cursor = 0, start
            while cursor < end:
                chunk_end = min(cursor + timedelta(minutes=5 * 499), end)
                p = {"symbol": sym, "period": "5m", "limit": 500, "startTime": to_ms(cursor), "endTime": to_ms(chunk_end)}
                for r in rest._get("/futures/data/openInterestHist", p):
                    conn.execute("INSERT INTO open_interest (symbol, ts, oi, oi_value, source) VALUES (%s,%s,%s,%s,'hist')"
                                 " ON CONFLICT (symbol, ts) DO UPDATE SET oi_value=EXCLUDED.oi_value",
                                 (sym, to_dt(int(r["timestamp"])), float(r["sumOpenInterest"]),
                                  float(r["sumOpenInterestValue"])))
                    n += 1
                for r in rest._get("/futures/data/globalLongShortAccountRatio", p):
                    conn.execute("INSERT INTO positioning_stats (symbol, ts, long_short_ratio, long_account, short_account)"
                                 " VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                                 (sym, to_dt(int(r["timestamp"])), float(r["longShortRatio"]),
                                  float(r["longAccount"]), float(r["shortAccount"])))
                conn.commit()
                cursor = chunk_end
            out[sym] = n
    return out
