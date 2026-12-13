"""Paper trader: live Binance public data, real features/regime/strategy/risk, SIMULATED fills.
It never sends an order to any exchange. The loop itself lives in trader.py and is shared with
the Binance testnet executor; this module only wires in the simulated broker."""
from __future__ import annotations

from .config import Settings
from .data.binance import BinanceClient
from .execution.brokers import SimBroker
from .trader import Trader


class PaperTrader(Trader):
    def __init__(self, s: Settings | None = None, client: BinanceClient | None = None, alerter=None):
        super().__init__(s, client, None, alerter)
        self.broker = SimBroker(self.s)
        self.venue = "paper"


def make_testnet_trader(s: Settings, client: BinanceClient | None = None, signed=None, alerter=None) -> Trader:
    """Trader wired to the Binance USD-M testnet broker."""
    from . import db
    from .execution.brokers import BinanceBroker
    from .execution.orders import OrderBook
    from .execution.signed import SignedClient
    if s.mode != "testnet":
        raise ValueError("set TB_MODE=testnet to run the testnet executor")
    signed = signed or SignedClient(s.binance_base_url, s.testnet_api_key.get_secret_value(),
                                    s.testnet_api_secret.get_secret_value(), s.recv_window_ms)
    broker = BinanceBroker(s, signed, OrderBook(db.connect, "testnet"))
    return Trader(s, client or BinanceClient(s.binance_base_url), broker, alerter)
