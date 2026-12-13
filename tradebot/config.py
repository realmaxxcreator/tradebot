"""Central configuration. Every value can be overridden by an environment variable
(prefix TB_) or by the .env file.

Modes:
- paper   : live public data, simulated fills (default)
- testnet : Binance USD-M futures TESTNET (demo-fapi.binance.com), real orders with test funds
- live    : NOT available. Refused here on purpose (spec M12 needs explicit authorization,
            which is a code change plus a signed-off acceptance report, not a config flag).
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MAINNET_REST = "https://fapi.binance.com"
TESTNET_REST = "https://demo-fapi.binance.com"
MAINNET_WS = "wss://fstream.binance.com"
TESTNET_WS = "wss://demo-fstream.binance.com"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TB_", env_file=".env", extra="ignore")

    # --- Environment -------------------------------------------------------
    mode: str = "paper"
    database_url: str = "postgresql://tradebot:tradebot@localhost:5432/tradebot"
    binance_base_url: str = ""          # empty = chosen from mode
    binance_ws_url: str = ""            # empty = chosen from mode
    testnet_api_key: SecretStr = SecretStr("")
    testnet_api_secret: SecretStr = SecretStr("")
    recv_window_ms: int = 5000
    log_json: bool = False

    # --- Market ------------------------------------------------------------
    symbols: list[str] = Field(default_factory=lambda: ["BTCUSDT", "ETHUSDT"])
    signal_tf: str = "15m"
    confirm_tf: str = "1h"
    monitor_tf: str = "1m"
    strategies: list[str] = Field(default_factory=lambda: [
        "trend", "breakout", "mean_reversion", "momentum", "order_flow", "hybrid"])
    active_strategy: str = "trend"
    paused_strategies: list[str] = Field(default_factory=list)

    # --- Costs (verify against your current Binance fee tier) --------------
    taker_fee: float = 0.0005   # 0.05 %
    maker_fee: float = 0.0002   # 0.02 %
    slippage_bps: float = 2.0   # per fill, in basis points

    # --- Risk (spec Part XI defaults) --------------------------------------
    starting_equity: float = 10_000.0
    risk_per_trade: float = 0.0025
    max_daily_loss: float = 0.01
    max_weekly_loss: float = 0.025
    max_drawdown: float = 0.05
    max_concurrent_positions: int = 2
    max_leverage: float = 2.0
    max_consecutive_losses: int = 3
    block_correlated_same_direction: bool = True
    correlated_groups: list[list[str]] = Field(default_factory=lambda: [["BTCUSDT", "ETHUSDT"]])

    # --- Intraday rules ------------------------------------------------------
    daily_cutoff_utc: str = "23:45"
    no_new_entries_minutes: int = 60
    max_data_staleness_s: int = 180

    # --- Trader loop ---------------------------------------------------------
    poll_seconds: int = 15
    signal_expiry_bars: int = 1
    order_fill_timeout_s: float = 10.0

    # --- Optional ML trade filter (must be APPROVED in ml_models; it can only veto) ----
    ml_filter_model: str = ""           # "name:version", e.g. "momentum-filter:202612131200-ab12cd"
    ml_threshold: float = 0.5

    # --- Alerts --------------------------------------------------------------
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    alert_webhook_url: str = ""
    heartbeat_alert_after_s: int = 180

    @field_validator("max_leverage")
    @classmethod
    def _cap_leverage(cls, v: float) -> float:
        if v <= 0 or v > 2.0:
            raise ValueError("max_leverage must be in (0, 2]; raising it requires a spec change")
        return v

    @field_validator("mode")
    @classmethod
    def _no_live(cls, v: str) -> str:
        if v not in ("paper", "testnet"):
            raise ValueError("mode must be 'paper' or 'testnet'. Live trading is not available in this build.")
        return v

    @model_validator(mode="after")
    def _endpoints(self):
        if not self.binance_base_url:
            self.binance_base_url = TESTNET_REST if self.mode == "testnet" else MAINNET_REST
        if not self.binance_ws_url:
            self.binance_ws_url = TESTNET_WS if self.mode == "testnet" else MAINNET_WS
        if self.mode == "testnet" and "demo-fapi" not in self.binance_base_url and "testnet" not in self.binance_base_url:
            raise ValueError("testnet mode must point at a Binance testnet URL")
        return self

    @property
    def cutoff_minutes(self) -> int:
        h, m = self.daily_cutoff_utc.split(":")
        return int(h) * 60 + int(m)

    @property
    def venue(self) -> str:
        return self.mode


@lru_cache
def get_settings() -> Settings:
    return Settings()
