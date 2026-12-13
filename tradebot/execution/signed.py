"""Signed REST client for Binance USD-M futures (testnet by default).

Safety rules (spec 12.3):
- Read-only (GET) calls may be retried.
- Order-placing calls are NEVER retried blindly. A timeout, a dropped connection or the
  503 "Unknown error" response raise UnknownOutcome, and the caller must query the exchange
  by client order id before doing anything else.
- A 429 / 418 means the request was rejected, so it is safe to report as not executed.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import httpx

log = logging.getLogger("signed")


class ExchangeError(Exception):
    def __init__(self, status: int, code: int | None, msg: str):
        super().__init__(f"HTTP {status} code={code} {msg}")
        self.status, self.code, self.msg = status, code, msg


class UnknownOutcome(Exception):
    """The request may or may not have been executed. Reconcile before acting."""


class SignedClient:
    def __init__(self, base_url: str, api_key: str, api_secret: str, recv_window: int = 5000,
                 transport: httpx.BaseTransport | None = None, timeout: float = 10.0, max_retries: int = 4):
        if not api_key or not api_secret:
            raise ValueError("testnet API key and secret are required (TB_TESTNET_API_KEY / TB_TESTNET_API_SECRET)")
        self.base_url = base_url
        self._key = api_key
        self._secret = api_secret.encode()
        self.recv_window = recv_window
        self.time_offset_ms = 0
        self.max_retries = max_retries
        self.client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport,
                                   headers={"X-MBX-APIKEY": api_key})
        self.last_weight: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers
    def sync_time(self) -> int:
        t0 = time.time()
        server = self.client.get("/fapi/v1/time").json()["serverTime"]
        local = int((t0 + time.time()) / 2 * 1000)
        self.time_offset_ms = server - local
        return self.time_offset_ms

    def _sign(self, params: dict) -> str:
        p = {k: v for k, v in params.items() if v is not None}
        p["timestamp"] = int(time.time() * 1000) + self.time_offset_ms
        p["recvWindow"] = self.recv_window
        q = urlencode(p)
        sig = hmac.new(self._secret, q.encode(), hashlib.sha256).hexdigest()
        return f"{q}&signature={sig}"

    @staticmethod
    def _error(r: httpx.Response) -> ExchangeError:
        try:
            j = r.json()
            return ExchangeError(r.status_code, j.get("code"), str(j.get("msg")))
        except Exception:
            return ExchangeError(r.status_code, None, r.text[:200])

    def request(self, method: str, path: str, params: dict | None = None, signed: bool = True,
                safe_retry: bool | None = None):
        safe = method == "GET" if safe_retry is None else safe_retry
        delay, resynced = 1.0, False
        for attempt in range(1, self.max_retries + 1):
            query = self._sign(params or {}) if signed else urlencode(params or {})
            url = f"{path}?{query}" if query else path
            try:
                r = self.client.request(method, url)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if not safe:
                    raise UnknownOutcome(f"{method} {path}: {type(e).__name__}") from e
                if attempt == self.max_retries:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            self.last_weight = {k: v for k, v in r.headers.items() if k.lower().startswith("x-mbx-")}
            if r.status_code in (418, 429):
                if not safe or attempt == self.max_retries:
                    raise self._error(r)
                time.sleep(float(r.headers.get("Retry-After", delay * 2)))
                delay = min(delay * 2, 60)
                continue
            if r.status_code >= 500:
                body = r.text
                if "Unknown error" in body or not safe:
                    # Binance: execution status unknown. Never treat as a failure; reconcile.
                    raise UnknownOutcome(f"{method} {path}: HTTP {r.status_code} {body[:120]}")
                if attempt == self.max_retries:
                    raise self._error(r)
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if r.status_code >= 400:
                err = self._error(r)
                if err.code == -1021 and not resynced:  # timestamp outside recvWindow: request rejected, safe
                    self.sync_time()
                    resynced = True
                    continue
                raise err
            return r.json()
        raise RuntimeError("unreachable")

    # ------------------------------------------------------------------ endpoints used
    def position_mode_dual(self) -> bool:
        return bool(self.request("GET", "/fapi/v1/positionSide/dual")["dualSidePosition"])

    def set_leverage(self, symbol: str, leverage: int):
        return self.request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, safe_retry=True)

    def set_isolated(self, symbol: str) -> None:
        try:
            self.request("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, safe_retry=True)
        except ExchangeError as e:
            if e.code not in (-4046, -4048):  # already isolated / cannot change with open position
                raise

    def position_amount(self, symbol: str) -> tuple[float, float]:
        rows = self.request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
        amt = sum(float(r["positionAmt"]) for r in rows)
        entry = next((float(r["entryPrice"]) for r in rows if float(r["positionAmt"]) != 0), 0.0)
        return amt, entry

    def balance_usdt(self) -> float | None:
        for b in self.request("GET", "/fapi/v3/balance"):
            if b.get("asset") == "USDT":
                return float(b["balance"])
        return None

    def new_order(self, **p):
        return self.request("POST", "/fapi/v1/order", p, safe_retry=False)

    def query_order(self, symbol: str, client_id: str):
        return self.request("GET", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id})

    def cancel_order(self, symbol: str, client_id: str):
        return self.request("DELETE", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id},
                            safe_retry=True)

    def open_orders(self, symbol: str):
        return self.request("GET", "/fapi/v1/openOrders", {"symbol": symbol})

    def new_algo_order(self, **p):
        return self.request("POST", "/fapi/v1/algoOrder", {"algoType": "CONDITIONAL", **p}, safe_retry=False)

    def query_algo_order(self, client_algo_id: str):
        return self.request("GET", "/fapi/v1/algoOrder", {"clientAlgoId": client_algo_id})

    def open_algo_orders(self, symbol: str):
        return self.request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol, "algoType": "CONDITIONAL"})

    def cancel_all_algo(self, symbol: str):
        return self.request("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": symbol}, safe_retry=True)

    def cancel_all_orders(self, symbol: str):
        return self.request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol}, safe_retry=True)

    def user_trades(self, symbol: str, start_ms: int | None = None, order_id: int | None = None):
        return self.request("GET", "/fapi/v1/userTrades",
                            {"symbol": symbol, "startTime": start_ms, "orderId": order_id, "limit": 1000})
