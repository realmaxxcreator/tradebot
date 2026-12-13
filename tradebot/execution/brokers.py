"""Brokers turn an approved trade into a position and manage its exits.

- SimBroker      : simulated fills (paper trading). Exits are checked locally on 1m candles.
- BinanceBroker  : Binance USD-M TESTNET. Market entry, exchange-side protective stop and
                   take-profit (algo orders, closePosition=true, mark-price trigger), partial-fill
                   handling, UNKNOWN reconciliation, startup reconciliation of positions and orders.

The trader never talks to the exchange directly; it only calls the broker interface.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

from ..config import Settings
from ..engine import Position, check_exit_on_bar, check_exit_on_price, fee, slip
from . import orders as O
from .signed import ExchangeError, SignedClient, UnknownOutcome

log = logging.getLogger("broker")


def _decimals(step: float) -> int:
    return max(0, -int(math.floor(math.log10(step)))) if step > 0 else 8


def fmt(v: float, step: float) -> str:
    return f"{v:.{_decimals(step)}f}"


def round_step(v: float, step: float) -> float:
    return round(math.floor(v / step + 1e-9) * step, _decimals(step))


def round_tick(v: float, tick: float) -> float:
    return round(round(v / tick) * tick, _decimals(tick))


class Broker:
    venue = "paper"

    def setup(self, trader, now: datetime) -> str:
        return "ok"

    def open(self, trader, sym: str, sig, qty: float, price: float, now: datetime) -> dict | None:
        raise NotImplementedError

    def protect(self, trader, p: Position) -> bool:
        return True

    def check(self, trader, p: Position, m: dict, now: datetime) -> dict | None:
        raise NotImplementedError

    def close(self, trader, p: Position, price: float, now: datetime, reason: str) -> dict:
        raise NotImplementedError

    def cancel_pending(self, trader) -> int:
        return 0

    def info(self) -> dict:
        return {"venue": self.venue}


class SimBroker(Broker):
    venue = "paper"

    def __init__(self, s: Settings):
        self.s = s

    def open(self, trader, sym, sig, qty, price, now):
        px = slip(price, sig.direction, True, self.s)
        if (sig.direction == "LONG" and px <= sig.stop) or (sig.direction == "SHORT" and px >= sig.stop):
            return None
        return {"entry_price": px, "qty": qty, "entry_fee": fee(px, qty, self.s), "expected": price}

    def check(self, trader, p, m, now):
        hit = None
        for c in m["m1_since"](p):
            hit = check_exit_on_bar(p, c["open"], c["high"], c["low"])
            if hit:
                break
        hit = hit or check_exit_on_price(p, m["price"])
        if not hit:
            return None
        px = slip(hit[1], p.side, False, self.s)
        return {"exit_price": px, "exit_fee": fee(px, p.qty, self.s), "reason": hit[0]}

    def close(self, trader, p, price, now, reason):
        px = slip(price, p.side, False, self.s)
        return {"exit_price": px, "exit_fee": fee(px, p.qty, self.s), "reason": reason}


class BinanceBroker(Broker):
    venue = "testnet"

    def __init__(self, s: Settings, client: SignedClient, book: O.OrderBook, sleep=time.sleep):
        self.s, self.c, self.book, self.sleep = s, client, book, sleep
        self.checks = 0
        self.last_balance: float | None = None

    # ------------------------------------------------------------------ helpers
    def _filters(self, trader, sym):
        return trader.filters[sym]

    def _submit(self, o: O.Order, send) -> O.Order:
        """Send an order exactly once. On an unknown outcome, reconcile instead of resending."""
        self.book.move(o, O.RISK_APPROVED)
        self.book.move(o, O.SUBMITTED)
        t0 = time.time()
        try:
            resp = send()
        except UnknownOutcome as e:
            self.book.move(o, O.UNKNOWN, error=str(e)[:300])
            return self.resolve(o)
        except ExchangeError as e:
            self.book.move(o, O.REJECTED, error=str(e)[:300])
            return o
        self.book.annotate(o, latency_ms=int((time.time() - t0) * 1000))
        return self.book.apply_exchange(o, resp)

    def resolve(self, o: O.Order, attempts: int = 5) -> O.Order:
        """Ask the exchange what happened to an order whose outcome is unknown."""
        for i in range(attempts):
            try:
                resp = (self.c.query_algo_order(o.client_order_id) if o.is_algo
                        else self.c.query_order(o.symbol, o.client_order_id))
                return self.book.apply_exchange(o, resp)
            except ExchangeError as e:
                if e.code in (-2013, -2011) or "not exist" in e.msg.lower():
                    return self.book.move(o, O.REJECTED, error="not found on exchange after unknown outcome")
                log.warning("resolve %s failed: %s", o.client_order_id, e)
            except UnknownOutcome:
                pass
            self.sleep(min(2 ** i, 10))
        return o  # still UNKNOWN: trader keeps entries blocked via reconciliation status

    def _wait_fill(self, o: O.Order) -> O.Order:
        deadline = time.time() + self.s.order_fill_timeout_s
        while o.status not in O.TERMINAL and o.status != O.UNKNOWN and time.time() < deadline:
            self.sleep(0.5)
            try:
                o = self.book.apply_exchange(o, self.c.query_order(o.symbol, o.client_order_id))
            except (ExchangeError, UnknownOutcome) as e:
                log.warning("query fill %s: %s", o.client_order_id, e)
        if o.status in (O.ACKNOWLEDGED, O.PARTIALLY_FILLED):
            # Partial or unfilled market order after the timeout: cancel the rest, keep what filled.
            try:
                o = self.book.apply_exchange(o, self.c.cancel_order(o.symbol, o.client_order_id))
            except ExchangeError as e:
                log.warning("cancel remainder %s: %s", o.client_order_id, e)
                o = self.resolve(o)
        return o

    def _commission(self, o: O.Order) -> float:
        try:
            trades = self.c.user_trades(o.symbol, order_id=int(o.exchange_order_id)) if o.exchange_order_id else []
            usdt = [float(t["commission"]) for t in trades if t.get("commissionAsset") == "USDT"]
            if usdt and len(usdt) == len(trades):
                return sum(usdt)
        except Exception as e:  # fall back to the fee estimate
            log.warning("commission lookup failed: %s", e)
        return fee(o.avg_price or 0, o.filled_qty, self.s)

    def _market(self, trader, sym, side, qty, purpose, expected, reduce_only=False, position_id=None) -> O.Order:
        f = self._filters(trader, sym)
        qty = round_step(qty, f.step_size)
        o = self.book.create(purpose=purpose, symbol=sym, side=side, type="MARKET", qty=qty, reduce_only=reduce_only,
                             expected_price=expected, position_id=position_id)
        params = dict(symbol=sym, side=side, type="MARKET", quantity=fmt(qty, f.step_size),
                      newClientOrderId=o.client_order_id, newOrderRespType="RESULT")
        if reduce_only:
            params["reduceOnly"] = "true"
        o = self._submit(o, lambda: self.c.new_order(**params))
        o = self._wait_fill(o)
        if o.filled_qty > 0:
            self.book.annotate(o, commission=self._commission(o))
        return o

    # ------------------------------------------------------------------ broker interface
    def setup(self, trader, now):
        problems = []
        try:
            self.c.sync_time()
            if self.c.position_mode_dual():
                return "hedge mode is on: switch the testnet account to one-way mode"
            for sym in trader.s.symbols:
                self.c.set_leverage(sym, max(1, int(math.ceil(self.s.max_leverage))))
                self.c.set_isolated(sym)
            # 1) orders whose outcome we never learned
            for row in self.book.pending():
                o = self.book.load(row)
                if o.status in (O.RISK_APPROVED,):
                    self.book.move(o, O.REJECTED, error="never submitted (crash before send)")
                    continue
                self.resolve(o)
            # 2) positions: exchange is the source of truth
            for sym in trader.s.symbols:
                amt, entry = self.c.position_amount(sym)
                p = trader.positions.get(sym)
                if amt == 0 and p is not None:
                    res = self._exit_from_trades(p, reason="closed_while_offline")
                    trader._finalize(p, res, now)
                    self.c.cancel_all_algo(sym)
                elif amt != 0 and p is None:
                    # A position the bot does not own: never manage blind. Close it and alert.
                    side = "SELL" if amt > 0 else "BUY"
                    o = self._market(trader, sym, side, abs(amt), "exit", entry, reduce_only=True)
                    trader.alert("critical", f"{sym}: unknown exchange position {amt} found at startup and closed "
                                             f"({o.status}). Use a dedicated testnet account for the bot.")
                    self.c.cancel_all_algo(sym)
                    if o.status != O.FILLED:
                        problems.append(f"{sym}: could not close unknown position")
                elif amt != 0 and p is not None:
                    if abs(abs(amt) - p.qty) > self._filters(trader, sym).step_size / 2:
                        trader.alert("warning", f"{sym}: DB qty {p.qty} != exchange {abs(amt)}; using exchange qty")
                        p.qty = abs(amt)
                        trader.update_position_qty(p)
                    if not self._has_stop(sym) and not self.protect(trader, p):
                        problems.append(f"{sym}: could not restore protective stop")
                else:
                    self.c.cancel_all_algo(sym)       # leftovers from closed positions
                    self.c.cancel_all_orders(sym)
            self.last_balance = self.c.balance_usdt()
        except (ExchangeError, UnknownOutcome) as e:
            problems.append(f"exchange error during reconciliation: {e}")
        still_unknown = [r["client_order_id"] for r in self.book.pending() if r["status"] == O.UNKNOWN]
        if still_unknown:
            problems.append(f"{len(still_unknown)} order(s) still UNKNOWN")
        return "ok" if not problems else "; ".join(problems)

    def _has_stop(self, sym) -> bool:
        try:
            return any(a.get("orderType", a.get("type")) == "STOP_MARKET" for a in self.c.open_algo_orders(sym))
        except (ExchangeError, UnknownOutcome):
            return False

    def open(self, trader, sym, sig, qty, price, now):
        side = "BUY" if sig.direction == "LONG" else "SELL"
        o = self._market(trader, sym, side, qty, "entry", price)
        if o.filled_qty <= 0 or not o.avg_price:
            trader.alert("warning", f"{o.symbol} entry not filled ({o.status}): {o.error or ''}")
            return None
        return {"entry_price": o.avg_price, "qty": o.filled_qty, "entry_fee": o.commission, "expected": price,
                "order": o}

    def _algo(self, trader, p: Position, purpose: str, otype: str, trigger: float) -> O.Order:
        f = self._filters(trader, p.symbol)
        side = "SELL" if p.side == "LONG" else "BUY"
        trig = round_tick(trigger, f.tick_size)
        o = self.book.create(purpose=purpose, symbol=p.symbol, side=side, type=otype, trigger_price=trig,
                             close_position=True, is_algo=True, position_id=p.id)
        return self._submit(o, lambda: self.c.new_algo_order(
            symbol=p.symbol, side=side, type=otype, triggerPrice=fmt(trig, f.tick_size), closePosition="true",
            workingType="MARK_PRICE", priceProtect="true", clientAlgoId=o.client_order_id))

    def protect(self, trader, p):
        sl = self._algo(trader, p, "stop", "STOP_MARKET", p.stop)
        ok = sl.status in (O.ACKNOWLEDGED, O.FILLED)
        if p.target is not None:
            tp = self._algo(trader, p, "target", "TAKE_PROFIT_MARKET", p.target)
            if tp.status not in (O.ACKNOWLEDGED, O.FILLED):
                trader.alert("warning", f"{p.symbol}: take-profit order failed ({tp.error}); stop is in place")
        return ok

    def _exit_from_trades(self, p: Position, reason: str, fallback_price: float | None = None) -> dict:
        try:
            start = int(datetime.fromisoformat(str(p.entry_time)).timestamp() * 1000) if not isinstance(
                p.entry_time, datetime) else int(p.entry_time.timestamp() * 1000)
            exit_side = "SELL" if p.side == "LONG" else "BUY"
            trades = [t for t in self.c.user_trades(p.symbol, start_ms=start) if t["side"] == exit_side]
            q = sum(float(t["qty"]) for t in trades)
            if q > 0:
                px = sum(float(t["qty"]) * float(t["price"]) for t in trades) / q
                com = sum(float(t["commission"]) for t in trades if t.get("commissionAsset") == "USDT")
                return {"exit_price": px, "exit_fee": com, "reason": reason}
        except Exception as e:
            log.warning("exit trade lookup failed: %s", e)
        px = fallback_price or p.entry_price
        return {"exit_price": px, "exit_fee": fee(px, p.qty, self.s), "reason": reason + " (estimated)"}

    def check(self, trader, p, m, now):
        self.checks += 1
        try:
            amt, _ = self.c.position_amount(p.symbol)
        except (ExchangeError, UnknownOutcome) as e:
            trader.alert("warning", f"{p.symbol}: position check failed: {e}", key=f"poscheck-{p.symbol}")
            return None
        if amt != 0:
            if self.checks % 20 == 0 and not self._has_stop(p.symbol):
                trader.alert("critical", f"{p.symbol}: protective stop missing, re-placing")
                if not self.protect(trader, p):
                    return self.close(trader, p, m["price"], now, "protection_failed")
            return None
        reason = "closed_on_exchange"
        for o in self.book.for_position(p.id):
            if o.status in (O.ACKNOWLEDGED, O.SUBMITTED, O.UNKNOWN):
                o = self.resolve(o, attempts=1)
            if o.status == O.FILLED:
                reason = o.purpose  # stop / target
        self._cancel_algos(p)
        return self._exit_from_trades(p, reason, m["price"])

    def _cancel_algos(self, p: Position) -> None:
        try:
            self.c.cancel_all_algo(p.symbol)
        except (ExchangeError, UnknownOutcome) as e:
            log.warning("cancel algos %s: %s", p.symbol, e)
        for o in self.book.for_position(p.id):
            if o.status in (O.ACKNOWLEDGED, O.UNKNOWN):
                try:
                    self.resolve(o, attempts=1)
                except Exception:
                    pass

    def close(self, trader, p, price, now, reason):
        self._cancel_algos(p)
        amt, _ = self.c.position_amount(p.symbol)
        if amt == 0:
            return self._exit_from_trades(p, reason, price)
        side = "SELL" if amt > 0 else "BUY"
        o = self._market(trader, p.symbol, side, abs(amt), "exit", price, reduce_only=True, position_id=p.id)
        if o.filled_qty <= 0:
            raise RuntimeError(f"{p.symbol}: exit order not filled ({o.status} {o.error})")
        return {"exit_price": o.avg_price, "exit_fee": o.commission, "reason": reason}

    def cancel_pending(self, trader) -> int:
        n = 0
        for sym in trader.s.symbols:
            if sym in trader.positions:
                continue  # protective orders of open positions are not "pending" orders
            try:
                self.c.cancel_all_algo(sym)
                self.c.cancel_all_orders(sym)
                n += 1
            except (ExchangeError, UnknownOutcome) as e:
                log.warning("cancel pending %s: %s", sym, e)
        return n

    def info(self):
        try:
            self.last_balance = self.c.balance_usdt()
        except Exception:
            pass
        return {"venue": self.venue, "exchange_balance_usdt": self.last_balance,
                "pending_orders": len(self.book.pending()), "rate_limit": self.c.last_weight}

