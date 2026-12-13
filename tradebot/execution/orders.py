"""Persistent order state machine (spec 12.2). Every transition is validated and written to
`order_events`, so the full lifecycle of every order can be audited and replayed."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field

CREATED, RISK_APPROVED, SUBMITTED, ACKNOWLEDGED = "CREATED", "RISK_APPROVED", "SUBMITTED", "ACKNOWLEDGED"
PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED, EXPIRED, UNKNOWN = (
    "PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED", "EXPIRED", "UNKNOWN")
TERMINAL = {FILLED, CANCELLED, REJECTED, EXPIRED}

ALLOWED = {
    CREATED: {RISK_APPROVED, REJECTED},
    RISK_APPROVED: {SUBMITTED, REJECTED},
    SUBMITTED: {ACKNOWLEDGED, PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED, EXPIRED, UNKNOWN},
    ACKNOWLEDGED: {PARTIALLY_FILLED, FILLED, CANCELLED, EXPIRED, UNKNOWN},
    PARTIALLY_FILLED: {PARTIALLY_FILLED, FILLED, CANCELLED, EXPIRED, UNKNOWN},
    UNKNOWN: {ACKNOWLEDGED, PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED, EXPIRED, UNKNOWN},
}

# Binance order / algo-order statuses -> our states
EXCHANGE_MAP = {
    "NEW": ACKNOWLEDGED, "PARTIALLY_FILLED": PARTIALLY_FILLED, "FILLED": FILLED, "CANCELED": CANCELLED,
    "CANCELLED": CANCELLED, "EXPIRED": EXPIRED, "EXPIRED_IN_MATCH": EXPIRED, "REJECTED": REJECTED,
    "TRIGGERED": FILLED, "FINISHED": FILLED, "TRIGGERING": ACKNOWLEDGED,
}


class IllegalTransition(Exception):
    pass


@dataclass
class Order:
    venue: str
    purpose: str
    symbol: str
    side: str
    type: str
    qty: float | None = None
    price: float | None = None
    trigger_price: float | None = None
    reduce_only: bool = False
    close_position: bool = False
    is_algo: bool = False
    expected_price: float | None = None
    position_id: int | None = None
    client_order_id: str = ""
    status: str = CREATED
    exchange_order_id: str | None = None
    filled_qty: float = 0.0
    avg_price: float | None = None
    commission: float = 0.0
    latency_ms: int | None = None
    error: str | None = None
    id: int | None = None
    raw: dict = field(default_factory=dict)


def new_client_id(venue: str, purpose: str) -> str:
    # Binance: ^[.A-Z:/a-z0-9_-]{1,36}$
    return f"tb{venue[0]}-{purpose[:3]}-{uuid.uuid4().hex[:20]}"


class OrderBook:
    """Persists orders and enforces the state machine."""

    def __init__(self, conn_factory, venue: str):
        self.connect = conn_factory
        self.venue = venue

    def create(self, **kw) -> Order:
        o = Order(venue=self.venue, **kw)
        o.client_order_id = o.client_order_id or new_client_id(self.venue, o.purpose)
        with self.connect() as conn:
            o.id = conn.execute(
                "INSERT INTO orders (venue, client_order_id, is_algo, position_id, purpose, symbol, side, type, qty,"
                " price, trigger_price, reduce_only, close_position, status, expected_price)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (o.venue, o.client_order_id, o.is_algo, o.position_id, o.purpose, o.symbol, o.side, o.type, o.qty,
                 o.price, o.trigger_price, o.reduce_only, o.close_position, o.status, o.expected_price),
            ).fetchone()["id"]
            self._event(conn, o, None, CREATED, {})
        return o

    def _event(self, conn, o: Order, frm, to, detail) -> None:
        conn.execute("INSERT INTO order_events (client_order_id, from_status, to_status, detail) VALUES (%s,%s,%s,%s)",
                     (o.client_order_id, frm, to, json.dumps(detail, default=str)))

    def move(self, o: Order, to: str, **fields) -> Order:
        if to not in ALLOWED.get(o.status, set()):
            raise IllegalTransition(f"{o.client_order_id}: {o.status} -> {to}")
        frm = o.status
        o.status = to
        for k, v in fields.items():
            setattr(o, k, v)
        with self.connect() as conn:
            conn.execute(
                "UPDATE orders SET status=%s, exchange_order_id=%s, filled_qty=%s, avg_price=%s, commission=%s,"
                " latency_ms=%s, error=%s, position_id=%s, updated_at=now() WHERE id=%s",
                (o.status, o.exchange_order_id, o.filled_qty, o.avg_price, o.commission, o.latency_ms, o.error,
                 o.position_id, o.id),
            )
            self._event(conn, o, frm, to, {k: v for k, v in fields.items() if k != "raw"})
        return o

    def apply_exchange(self, o: Order, resp: dict) -> Order:
        """Move an order to the state the exchange reports (normal or algo order payload)."""
        st = EXCHANGE_MAP.get(resp.get("status") or resp.get("algoStatus") or "", UNKNOWN)
        filled = float(resp.get("executedQty") or o.filled_qty or 0)
        avg = float(resp["avgPrice"]) if resp.get("avgPrice") not in (None, "", "0", "0.0", "0.00000") else o.avg_price
        exid = str(resp.get("orderId") or resp.get("algoId") or o.exchange_order_id or "") or None
        if st == o.status and st != PARTIALLY_FILLED:
            o.filled_qty, o.avg_price, o.exchange_order_id = filled, avg, exid
            return o
        return self.move(o, st, filled_qty=filled, avg_price=avg, exchange_order_id=exid, raw=resp)

    def annotate(self, o: Order, **fields) -> Order:
        """Update non-state fields (commission, latency, position link) without a transition."""
        for k, v in fields.items():
            setattr(o, k, v)
        with self.connect() as conn:
            conn.execute("UPDATE orders SET commission=%s, latency_ms=%s, position_id=%s, error=%s, updated_at=now()"
                         " WHERE id=%s", (o.commission, o.latency_ms, o.position_id, o.error, o.id))
        return o

    def for_position(self, position_id: int, algo_only: bool = True) -> list[Order]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM orders WHERE position_id=%s AND (%s = FALSE OR is_algo) ORDER BY id",
                                (position_id, algo_only)).fetchall()
        return [self.load(r) for r in rows]

    def pending(self) -> list[dict]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM orders WHERE venue=%s AND status IN ('RISK_APPROVED','SUBMITTED','ACKNOWLEDGED',"
                "'PARTIALLY_FILLED','UNKNOWN') ORDER BY id", (self.venue,)).fetchall()

    def load(self, row: dict) -> Order:
        o = Order(venue=row["venue"], purpose=row["purpose"], symbol=row["symbol"], side=row["side"], type=row["type"],
                  qty=float(row["qty"]) if row["qty"] is not None else None, is_algo=row["is_algo"],
                  trigger_price=float(row["trigger_price"]) if row["trigger_price"] is not None else None,
                  reduce_only=row["reduce_only"], close_position=row["close_position"],
                  position_id=row["position_id"], client_order_id=row["client_order_id"], status=row["status"],
                  exchange_order_id=row["exchange_order_id"], filled_qty=float(row["filled_qty"] or 0),
                  avg_price=float(row["avg_price"]) if row["avg_price"] is not None else None, id=row["id"])
        return o
