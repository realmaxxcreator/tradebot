-- 001_init: core schema for the MVP.
-- TimescaleDB is used when available; plain PostgreSQL works too.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS symbols (
    symbol        TEXT PRIMARY KEY,
    tick_size     NUMERIC(20, 10),
    step_size     NUMERIC(20, 10),
    min_qty       NUMERIC(20, 10),
    min_notional  NUMERIC(20, 8),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ohlcv (
    symbol          TEXT        NOT NULL,
    timeframe       TEXT        NOT NULL,
    open_time       TIMESTAMPTZ NOT NULL,
    close_time      TIMESTAMPTZ NOT NULL,
    open            NUMERIC(20, 8) NOT NULL,
    high            NUMERIC(20, 8) NOT NULL,
    low             NUMERIC(20, 8) NOT NULL,
    close           NUMERIC(20, 8) NOT NULL,
    volume          NUMERIC(28, 8) NOT NULL,
    quote_volume    NUMERIC(28, 8) NOT NULL,
    trades          BIGINT NOT NULL,
    taker_buy_base  NUMERIC(28, 8) NOT NULL,
    taker_buy_quote NUMERIC(28, 8) NOT NULL,
    source          TEXT NOT NULL DEFAULT 'binance_rest',
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, timeframe, open_time)
);

CREATE TABLE IF NOT EXISTS funding_rates (
    symbol        TEXT        NOT NULL,
    funding_time  TIMESTAMPTZ NOT NULL,
    funding_rate  NUMERIC(18, 10) NOT NULL,
    mark_price    NUMERIC(20, 8),
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, funding_time)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        PERFORM create_hypertable('ohlcv', 'open_time', if_not_exists => TRUE, migrate_data => TRUE);
        PERFORM create_hypertable('funding_rates', 'funding_time', if_not_exists => TRUE, migrate_data => TRUE);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS ingestion_runs (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    timeframe   TEXT,
    start_time  TIMESTAMPTZ,
    end_time    TIMESTAMPTZ,
    rows        INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL,
    message     TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS data_quality_log (
    id         BIGSERIAL PRIMARY KEY,
    symbol     TEXT NOT NULL,
    timeframe  TEXT NOT NULL,
    issue      TEXT NOT NULL,
    detail     JSONB,
    logged_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------- Research ----------------
CREATE TABLE IF NOT EXISTS backtest_runs (
    id            BIGSERIAL PRIMARY KEY,
    strategy      TEXT NOT NULL,
    strategy_ver  TEXT NOT NULL,
    symbols       TEXT[] NOT NULL,
    start_time    TIMESTAMPTZ NOT NULL,
    end_time      TIMESTAMPTZ NOT NULL,
    segment       TEXT NOT NULL,           -- in_sample / out_of_sample / full
    config        JSONB NOT NULL,
    metrics       JSONB NOT NULL,
    dataset_hash  TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS backtest_trades (
    id          BIGSERIAL PRIMARY KEY,
    run_id      BIGINT NOT NULL REFERENCES backtest_runs(id) ON DELETE CASCADE,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    entry_time  TIMESTAMPTZ NOT NULL,
    exit_time   TIMESTAMPTZ NOT NULL,
    entry_price NUMERIC(20, 8) NOT NULL,
    exit_price  NUMERIC(20, 8) NOT NULL,
    qty         NUMERIC(28, 10) NOT NULL,
    gross_pnl   NUMERIC(20, 8) NOT NULL,
    fees        NUMERIC(20, 8) NOT NULL,
    funding     NUMERIC(20, 8) NOT NULL,
    net_pnl     NUMERIC(20, 8) NOT NULL,
    exit_reason TEXT NOT NULL
);

-- ---------------- Paper trading ----------------
CREATE TABLE IF NOT EXISTS signals (
    id              BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,  -- strategy|symbol|bar_time
    symbol          TEXT NOT NULL,
    strategy        TEXT NOT NULL,
    strategy_ver    TEXT NOT NULL,
    direction       TEXT NOT NULL,          -- BUY / SELL / NO_TRADE
    bar_time        TIMESTAMPTZ NOT NULL,
    regime          TEXT,
    stop_price      NUMERIC(20, 8),
    target_price    NUMERIC(20, 8),
    features        JSONB,
    decision        TEXT NOT NULL,          -- APPROVED / REJECTED / NO_TRADE
    reject_reason   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS paper_positions (
    id            BIGSERIAL PRIMARY KEY,
    signal_id     BIGINT REFERENCES signals(id),
    symbol        TEXT NOT NULL,
    side          TEXT NOT NULL,             -- LONG / SHORT
    strategy      TEXT NOT NULL,
    qty           NUMERIC(28, 10) NOT NULL,
    entry_price   NUMERIC(20, 8) NOT NULL,
    stop_price    NUMERIC(20, 8) NOT NULL,
    target_price  NUMERIC(20, 8),
    entry_time    TIMESTAMPTZ NOT NULL,
    entry_fee     NUMERIC(20, 8) NOT NULL,
    status        TEXT NOT NULL DEFAULT 'OPEN',  -- OPEN / CLOSED
    exit_price    NUMERIC(20, 8),
    exit_time     TIMESTAMPTZ,
    exit_fee      NUMERIC(20, 8),
    funding       NUMERIC(20, 8) NOT NULL DEFAULT 0,
    net_pnl       NUMERIC(20, 8),
    exit_reason   TEXT
);
-- At most one open position per symbol (one-way mode), enforced by the database.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_position_per_symbol
    ON paper_positions (symbol) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS risk_events (
    id         BIGSERIAL PRIMARY KEY,
    kind       TEXT NOT NULL,
    detail     JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS account_snapshots (
    ts              TIMESTAMPTZ PRIMARY KEY,
    equity          NUMERIC(20, 8) NOT NULL,
    realized_pnl    NUMERIC(20, 8) NOT NULL,
    unrealized_pnl  NUMERIC(20, 8) NOT NULL,
    high_water_mark NUMERIC(20, 8) NOT NULL,
    trading_enabled BOOLEAN NOT NULL
);

CREATE TABLE IF NOT EXISTS system_state (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
