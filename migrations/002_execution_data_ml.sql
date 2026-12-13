-- 002: execution engine, advanced market data (M2), audit log and ML model registry.

-- ---------------- Positions: one table for paper and testnet, keyed by venue ----------------
ALTER TABLE paper_positions ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT 'paper';
ALTER TABLE paper_positions ADD COLUMN IF NOT EXISTS expected_entry NUMERIC(20, 8);
DROP INDEX IF EXISTS one_open_position_per_symbol;
CREATE UNIQUE INDEX IF NOT EXISTS one_open_position_per_venue_symbol
    ON paper_positions (venue, symbol) WHERE status = 'OPEN';
CREATE INDEX IF NOT EXISTS paper_positions_exit_time ON paper_positions (exit_time);

ALTER TABLE account_snapshots ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT 'paper';
ALTER TABLE account_snapshots DROP CONSTRAINT IF EXISTS account_snapshots_pkey;
ALTER TABLE account_snapshots ADD PRIMARY KEY (venue, ts);

-- ---------------- Orders (spec 12.2 state machine) ----------------
CREATE TABLE IF NOT EXISTS orders (
    id                BIGSERIAL PRIMARY KEY,
    venue             TEXT NOT NULL,
    client_order_id   TEXT NOT NULL UNIQUE,
    exchange_order_id TEXT,
    is_algo           BOOLEAN NOT NULL DEFAULT FALSE,
    position_id       BIGINT REFERENCES paper_positions(id),
    purpose           TEXT NOT NULL,          -- entry / stop / target / exit
    symbol            TEXT NOT NULL,
    side              TEXT NOT NULL,          -- BUY / SELL
    type              TEXT NOT NULL,          -- MARKET / LIMIT / STOP_MARKET / TAKE_PROFIT_MARKET
    qty               NUMERIC(28, 10),
    price             NUMERIC(20, 8),
    trigger_price     NUMERIC(20, 8),
    reduce_only       BOOLEAN NOT NULL DEFAULT FALSE,
    close_position    BOOLEAN NOT NULL DEFAULT FALSE,
    status            TEXT NOT NULL,          -- CREATED, RISK_APPROVED, SUBMITTED, ACKNOWLEDGED,
                                              -- PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED, EXPIRED, UNKNOWN
    filled_qty        NUMERIC(28, 10) NOT NULL DEFAULT 0,
    avg_price         NUMERIC(20, 8),
    commission        NUMERIC(20, 8) NOT NULL DEFAULT 0,
    expected_price    NUMERIC(20, 8),
    latency_ms        INTEGER,
    error             TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orders_open ON orders (venue, status) WHERE status IN ('SUBMITTED','ACKNOWLEDGED','PARTIALLY_FILLED','UNKNOWN');

CREATE TABLE IF NOT EXISTS order_events (
    id              BIGSERIAL PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    from_status     TEXT,
    to_status       TEXT NOT NULL,
    detail          JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------- Audit log (who changed what, from where) ----------------
CREATE TABLE IF NOT EXISTS audit_log (
    id         BIGSERIAL PRIMARY KEY,
    actor      TEXT NOT NULL,          -- cli / dashboard / bot
    action     TEXT NOT NULL,
    detail     JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------- M2 advanced market data ----------------
-- 1-minute order-flow bars built from the aggTrade stream (raw trades are too large to keep).
CREATE TABLE IF NOT EXISTS orderflow_1m (
    symbol        TEXT NOT NULL,
    minute        TIMESTAMPTZ NOT NULL,
    trades        INTEGER NOT NULL,
    buy_qty       NUMERIC(28, 8) NOT NULL,   -- aggressor = buyer
    sell_qty      NUMERIC(28, 8) NOT NULL,   -- aggressor = seller
    buy_notional  NUMERIC(28, 8) NOT NULL,
    sell_notional NUMERIC(28, 8) NOT NULL,
    large_qty     NUMERIC(28, 8) NOT NULL,   -- qty in trades >= large-trade threshold
    max_trade_qty NUMERIC(28, 8) NOT NULL,
    vwap          NUMERIC(20, 8),
    first_trade_id BIGINT,
    last_trade_id  BIGINT,
    PRIMARY KEY (symbol, minute)
);

CREATE TABLE IF NOT EXISTS book_snapshots (
    symbol       TEXT NOT NULL,
    ts           TIMESTAMPTZ NOT NULL,
    best_bid     NUMERIC(20, 8) NOT NULL,
    best_ask     NUMERIC(20, 8) NOT NULL,
    spread_bps   NUMERIC(12, 4) NOT NULL,
    bid_depth    NUMERIC(28, 8) NOT NULL,    -- base qty in the top N bid levels
    ask_depth    NUMERIC(28, 8) NOT NULL,
    imbalance    NUMERIC(10, 6) NOT NULL,    -- (bid - ask) / (bid + ask)
    imbalance_5  NUMERIC(10, 6) NOT NULL,    -- same, top 5 levels only
    levels       JSONB,                      -- top levels [[price, qty], ...] for reconstruction checks
    last_update_id BIGINT,
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS liquidations (
    id        BIGSERIAL PRIMARY KEY,
    symbol    TEXT NOT NULL,
    ts        TIMESTAMPTZ NOT NULL,
    side      TEXT NOT NULL,                 -- side of the liquidation order (SELL = longs liquidated)
    qty       NUMERIC(28, 8) NOT NULL,
    price     NUMERIC(20, 8) NOT NULL,
    notional  NUMERIC(28, 8) NOT NULL
);
CREATE INDEX IF NOT EXISTS liquidations_sym_ts ON liquidations (symbol, ts);

CREATE TABLE IF NOT EXISTS open_interest (
    symbol      TEXT NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,
    oi          NUMERIC(28, 8) NOT NULL,     -- contracts (base asset)
    oi_value    NUMERIC(28, 8),              -- USDT value, from history endpoint
    source      TEXT NOT NULL,               -- live / hist
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS positioning_stats (
    symbol        TEXT NOT NULL,
    ts            TIMESTAMPTZ NOT NULL,
    long_short_ratio NUMERIC(12, 6),
    long_account  NUMERIC(10, 6),
    short_account NUMERIC(10, 6),
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS premium_index (
    symbol            TEXT NOT NULL,
    ts                TIMESTAMPTZ NOT NULL,
    mark_price        NUMERIC(20, 8) NOT NULL,
    index_price       NUMERIC(20, 8),
    funding_rate      NUMERIC(18, 10),
    next_funding_time TIMESTAMPTZ,
    basis_bps         NUMERIC(12, 4),
    PRIMARY KEY (symbol, ts)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        PERFORM create_hypertable('orderflow_1m', 'minute', if_not_exists => TRUE, migrate_data => TRUE);
        PERFORM create_hypertable('book_snapshots', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
        PERFORM create_hypertable('open_interest', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
        PERFORM create_hypertable('premium_index', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
    END IF;
END $$;

-- ---------------- ML model registry (spec 9.3 / 9.4) ----------------
CREATE TABLE IF NOT EXISTS ml_models (
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    version       TEXT NOT NULL,
    strategy      TEXT NOT NULL,
    model_type    TEXT NOT NULL,
    feature_set   TEXT NOT NULL,
    dataset_hash  TEXT NOT NULL,
    params        JSONB NOT NULL,
    metrics       JSONB NOT NULL,
    status        TEXT NOT NULL DEFAULT 'candidate',   -- candidate / approved / retired
    approved_by   TEXT,
    approved_at   TIMESTAMPTZ,
    artifact_path TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (name, version)
);
