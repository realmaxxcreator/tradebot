"""Thin client for Binance USD-M Futures PUBLIC endpoints (no API key needed).
Retries with exponential backoff and honours rate-limit responses."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import httpx

from ..config import get_settings

log = logging.getLogger(__name__)

TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}


def to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class BinanceClient:
    def __init__(self, base_url: str | None = None, timeout: float = 10.0, max_retries: int = 5):
        self.base_url = base_url or get_settings().binance_base_url
        self.client = httpx.Client(base_url=self.base_url, timeout=timeout)
        self.max_retries = max_retries

    def _get(self, path: str, params: dict | None = None):
        delay = 1.0
        for attempt in range(1, self.max_retries + 1):
            try:
                r = self.client.get(path, params=params)
                if r.status_code in (418, 429):
                    wait = float(r.headers.get("Retry-After", delay * 2))
                    log.warning("rate limited (%s); sleeping %.1fs", r.status_code, wait)
                    time.sleep(wait)
                    delay = min(delay * 2, 60)
                    continue
                if r.status_code >= 500:
                    raise httpx.HTTPStatusError("server error", request=r.request, response=r)
                r.raise_for_status()
                return r.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                if attempt == self.max_retries:
                    raise
                log.warning("GET %s failed (%s), retry %d in %.1fs", path, e, attempt, delay)
                time.sleep(delay)
                delay = min(delay * 2, 60)
        raise RuntimeError("unreachable")

    # ------------------------------------------------------------------ endpoints
    def server_time(self) -> datetime:
        return to_dt(self._get("/fapi/v1/time")["serverTime"])

    def exchange_info(self, symbol: str) -> dict:
        info = self._get("/fapi/v1/exchangeInfo")
        for s in info["symbols"]:
            if s["symbol"] == symbol:
                f = {x["filterType"]: x for x in s["filters"]}
                return {
                    "symbol": symbol,
                    "tick_size": float(f["PRICE_FILTER"]["tickSize"]),
                    "step_size": float(f["LOT_SIZE"]["stepSize"]),
                    "min_qty": float(f["LOT_SIZE"]["minQty"]),
                    "min_notional": float(f.get("MIN_NOTIONAL", {}).get("notional", 5)),
                }
        raise KeyError(symbol)

    def klines(self, symbol: str, interval: str, start_ms: int | None = None,
               end_ms: int | None = None, limit: int = 1500) -> list[dict]:
        params: dict = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_ms is not None:
            params["startTime"] = start_ms
        if end_ms is not None:
            params["endTime"] = end_ms
        return [parse_kline(k) for k in self._get("/fapi/v1/klines", params)]

    def funding_rates(self, symbol: str, start_ms: int, end_ms: int | None = None,
                      limit: int = 1000) -> list[dict]:
        params: dict = {"symbol": symbol, "startTime": start_ms, "limit": limit}
        if end_ms is not None:
            params["endTime"] = end_ms
        out = []
        for r in self._get("/fapi/v1/fundingRate", params):
            out.append({
                "funding_time": to_dt(int(r["fundingTime"])),
                "funding_rate": float(r["fundingRate"]),
                "mark_price": float(r["markPrice"]) if r.get("markPrice") not in (None, "") else None,
            })
        return out

    def last_price(self, symbol: str) -> float:
        return float(self._get("/fapi/v1/ticker/price", {"symbol": symbol})["price"])


def parse_kline(k: list) -> dict:
    return {
        "open_time": to_dt(int(k[0])),
        "open": float(k[1]),
        "high": float(k[2]),
        "low": float(k[3]),
        "close": float(k[4]),
        "volume": float(k[5]),
        "close_time": to_dt(int(k[6])),
        "quote_volume": float(k[7]),
        "trades": int(k[8]),
        "taker_buy_base": float(k[9]),
        "taker_buy_quote": float(k[10]),
    }


def only_closed(rows: list[dict], now: datetime | None = None) -> list[dict]:
    """Drop the still-forming candle. Decisions use completed candles only."""
    now = now or datetime.now(timezone.utc)
    return [r for r in rows if r["close_time"] < now]
