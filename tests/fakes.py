"""Test doubles: a synthetic market-data client and a fake Binance USD-M futures exchange."""
from __future__ import annotations
import hashlib
import hmac
import json
from datetime import datetime, timezone
from urllib.parse import parse_qsl

import httpx
import pandas as pd

from synth import make_ohlcv, resample_1h

UTC = timezone.utc


def _rows(df: pd.DataFrame):
    out = []
    for t, r in df.iterrows():
        d = r.to_dict()
        d["open_time"] = t.to_pydatetime()
        d["close_time"] = r["close_time"].to_pydatetime()
        d["trades"] = int(d["trades"])
        out.append(d)
    return out


class FakeClient:
    """Serves synthetic candles 'as of' a movable clock."""

    def __init__(self):
        self.now = None
        base = make_ohlcv(3000, seed=21)
        self.data = {"BTCUSDT": base, "ETHUSDT": make_ohlcv(3000, seed=22, price=3000)}
        self.m1 = {k: v.resample("1min").ffill() for k, v in self.data.items()}
        self.price_override = {}

    def exchange_info(self, symbol):
        return {"symbol": symbol, "tick_size": 0.1, "step_size": 0.001, "min_qty": 0.001, "min_notional": 5}

    def klines(self, symbol, interval, start_ms=None, end_ms=None, limit=1500):
        df = self.data[symbol]
        if interval == "1h":
            df = resample_1h(df)
        elif interval == "1m":
            df = self.m1[symbol].copy()
            df["close_time"] = df.index + pd.Timedelta("1min") - pd.Timedelta(milliseconds=1)
        df = df[df.index <= pd.Timestamp(self.now)]
        return _rows(df.tail(limit))

    def last_price(self, symbol):
        if symbol in self.price_override:
            return self.price_override[symbol]
        df = self.data[symbol]
        return float(df[df.index <= pd.Timestamp(self.now)].close.iloc[-1])

    def funding_rates(self, symbol, start_ms, end_ms=None, limit=1000):
        return [{"funding_time": datetime.fromtimestamp(start_ms / 1000 + 60, UTC), "funding_rate": 0.0001,
                 "mark_price": None}]




class FakeBinance:
    """In-memory Binance USD-M futures (one-way mode) behind an httpx MockTransport.
    Supports the endpoints the broker uses, verifies HMAC signatures, and can inject failures:
      timeout_after_exec  - next order executes, then the connection times out (unknown outcome)
      timeout_before_exec - next order never reaches the matching engine, then a timeout
      partial_next        - next market order fills only half and stays PARTIALLY_FILLED
    """

    def __init__(self, secret: str, prices: dict):
        self.secret = secret.encode()
        self.prices = dict(prices)
        self.pos = {}            # symbol -> [amt, entry]
        self.orders = {}         # clientOrderId -> order dict
        self.algos = {}          # clientAlgoId -> algo dict
        self.trades = []
        self.next_id = 1000
        self.dual = False
        self.timeout_after_exec = self.timeout_before_exec = self.partial_next = False
        self.calls = []
        self.leverage = {}
        self.margin = {}

    def transport(self):
        return httpx.MockTransport(self.handle)

    def _id(self):
        self.next_id += 1
        return self.next_id

    def _err(self, status, code, msg):
        return httpx.Response(status, json={"code": code, "msg": msg})

    def _fill(self, sym, side, qty, price, order_id, ts):
        amt, entry = self.pos.get(sym, [0.0, 0.0])
        signed = qty if side == "BUY" else -qty
        new = amt + signed
        if amt == 0 or (amt > 0) == (signed > 0):
            entry = (abs(amt) * entry + qty * price) / (abs(amt) + qty) if (abs(amt) + qty) else 0
        self.pos[sym] = [round(new, 10), entry if new != 0 else 0.0]
        self.trades.append({"symbol": sym, "side": side, "qty": str(qty), "price": str(price), "orderId": order_id,
                            "commission": str(round(qty * price * 0.0005, 8)), "commissionAsset": "USDT",
                            "time": ts})

    def trigger(self, sym, purpose_type):
        """Simulate the mark price hitting a protective order: STOP_MARKET or TAKE_PROFIT_MARKET."""
        for a in self.algos.values():
            if a["symbol"] == sym and a["algoStatus"] == "NEW" and a["orderType"] == purpose_type:
                amt, _ = self.pos.get(sym, [0, 0])
                if amt:
                    self._fill(sym, a["side"], abs(amt), float(a["triggerPrice"]), self._id(), self.now_ms())
                a["algoStatus"] = "TRIGGERED"
        for a in self.algos.values():  # closePosition orders on a flat symbol are removed
            if a["symbol"] == sym and a["algoStatus"] == "NEW" and self.pos.get(sym, [0])[0] == 0:
                a["algoStatus"] = "CANCELED"

    @staticmethod
    def now_ms():
        return int(datetime.now(UTC).timestamp() * 1000)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        raw = request.url.query.decode()
        params = dict(parse_qsl(raw))
        self.calls.append((request.method, path, params))
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": self.now_ms()})
        # every other endpoint here is signed
        q, _, sig = raw.rpartition("&signature=")
        if request.headers.get("X-MBX-APIKEY") is None or not hmac.compare_digest(
                hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest(), sig):
            return self._err(401, -1022, "Signature for this request is not valid.")
        m, sym = request.method, params.get("symbol")
        if path == "/fapi/v1/positionSide/dual":
            return httpx.Response(200, json={"dualSidePosition": self.dual})
        if path == "/fapi/v1/leverage":
            self.leverage[sym] = int(params["leverage"])
            return httpx.Response(200, json={"symbol": sym, "leverage": int(params["leverage"])})
        if path == "/fapi/v1/marginType":
            if self.margin.get(sym) == "ISOLATED":
                return self._err(400, -4046, "No need to change margin type.")
            self.margin[sym] = "ISOLATED"
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if path == "/fapi/v3/positionRisk":
            amt, entry = self.pos.get(sym, [0.0, 0.0])
            return httpx.Response(200, json=[{"symbol": sym, "positionAmt": str(amt), "entryPrice": str(entry)}])
        if path == "/fapi/v3/balance":
            return httpx.Response(200, json=[{"asset": "USDT", "balance": "15000.0"}])
        if path == "/fapi/v1/order" and m == "POST":
            cid = params["newClientOrderId"]
            if self.timeout_before_exec:
                self.timeout_before_exec = False
                raise httpx.ReadTimeout("simulated timeout", request=request)
            if cid in self.orders:
                return self._err(400, -4116, "ClientOrderId is duplicated.")
            qty, px = float(params["quantity"]), self.prices[sym]
            if params.get("reduceOnly") == "true":
                qty = min(qty, abs(self.pos.get(sym, [0, 0])[0]))
            oid = self._id()
            filled = qty / 2 if self.partial_next else qty
            status = "PARTIALLY_FILLED" if self.partial_next else "FILLED"
            self.partial_next = False
            self._fill(sym, params["side"], filled, px, oid, self.now_ms())
            o = {"orderId": oid, "clientOrderId": cid, "symbol": sym, "status": status, "executedQty": str(filled),
                 "origQty": str(qty), "avgPrice": str(px), "side": params["side"], "type": "MARKET"}
            self.orders[cid] = o
            if self.timeout_after_exec:
                self.timeout_after_exec = False
                raise httpx.ReadTimeout("simulated timeout", request=request)
            return httpx.Response(200, json=o)
        if path == "/fapi/v1/order" and m == "GET":
            o = self.orders.get(params.get("origClientOrderId"))
            return httpx.Response(200, json=o) if o else self._err(400, -2013, "Order does not exist.")
        if path == "/fapi/v1/order" and m == "DELETE":
            o = self.orders.get(params.get("origClientOrderId"))
            if not o:
                return self._err(400, -2011, "Unknown order sent.")
            if o["status"] in ("NEW", "PARTIALLY_FILLED"):
                o["status"] = "CANCELED"
            return httpx.Response(200, json=o)
        if path == "/fapi/v1/algoOrder" and m == "POST":
            cid = params["clientAlgoId"]
            a = {"algoId": self._id(), "clientAlgoId": cid, "symbol": sym, "side": params["side"],
                 "orderType": params["type"], "triggerPrice": params["triggerPrice"], "algoStatus": "NEW",
                 "closePosition": params.get("closePosition")}
            self.algos[cid] = a
            return httpx.Response(200, json=a)
        if path == "/fapi/v1/algoOrder" and m == "GET":
            a = self.algos.get(params.get("clientAlgoId"))
            return httpx.Response(200, json=a) if a else self._err(400, -2013, "Order does not exist.")
        if path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=[a for a in self.algos.values()
                                             if a["symbol"] == sym and a["algoStatus"] == "NEW"])
        if path == "/fapi/v1/algoOpenOrders" and m == "DELETE":
            for a in self.algos.values():
                if a["symbol"] == sym and a["algoStatus"] == "NEW":
                    a["algoStatus"] = "CANCELED"
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if path == "/fapi/v1/allOpenOrders" and m == "DELETE":
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if path == "/fapi/v1/userTrades":
            ts = [t for t in self.trades if t["symbol"] == sym]
            if params.get("orderId"):
                ts = [t for t in ts if str(t["orderId"]) == params["orderId"]]
            if params.get("startTime"):
                ts = [t for t in ts if t["time"] >= int(params["startTime"])]
            return httpx.Response(200, json=ts)
        return self._err(404, -1, f"not implemented in fake: {m} {path}")
