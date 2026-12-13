"""Historical backfill: paginated, resumable, duplicate-safe (upsert)."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .. import db
from .binance import TF_MS, BinanceClient, only_closed, to_ms
from .validation import validate_ohlcv

log = logging.getLogger(__name__)


def backfill_klines(client: BinanceClient, symbol: str, timeframe: str, start: datetime,
                    end: datetime | None = None, resume: bool = True) -> int:
    end = end or datetime.now(timezone.utc)
    total = 0
    with db.connect() as conn:
        if resume:
            last = db.latest_open_time(conn, symbol, timeframe)
            if last and last >= start:
                start = last + timedelta(milliseconds=TF_MS[timeframe])
        run = conn.execute(
            "INSERT INTO ingestion_runs (kind, symbol, timeframe, start_time, end_time, status)"
            " VALUES ('klines', %s, %s, %s, %s, 'running') RETURNING id",
            (symbol, timeframe, start, end),
        ).fetchone()["id"]
        conn.commit()
        cursor = to_ms(start)
        end_ms = to_ms(end)
        try:
            while cursor < end_ms:
                rows = only_closed(client.klines(symbol, timeframe, start_ms=cursor, end_ms=end_ms))
                if not rows:
                    break
                total += db.upsert_ohlcv(conn, symbol, timeframe, rows)
                conn.commit()  # commit each page so an interruption can resume
                nxt = to_ms(rows[-1]["open_time"]) + TF_MS[timeframe]
                if nxt <= cursor:
                    break
                cursor = nxt
                log.info("%s %s: %d rows (up to %s)", symbol, timeframe, total, rows[-1]["open_time"])
            conn.execute(
                "UPDATE ingestion_runs SET status='ok', rows=%s, finished_at=now() WHERE id=%s", (total, run)
            )
        except Exception as e:
            conn.rollback()
            conn.execute(
                "UPDATE ingestion_runs SET status='failed', rows=%s, message=%s, finished_at=now() WHERE id=%s",
                (total, str(e)[:500], run),
            )
            conn.commit()
            raise
    return total


def backfill_funding(client: BinanceClient, symbol: str, start: datetime) -> int:
    total = 0
    cursor = to_ms(start)
    now_ms = to_ms(datetime.now(timezone.utc))
    with db.connect() as conn:
        while cursor < now_ms:
            rows = client.funding_rates(symbol, start_ms=cursor)
            if not rows:
                break
            total += db.upsert_funding(conn, symbol, rows)
            conn.commit()
            nxt = to_ms(rows[-1]["funding_time"]) + 1
            if nxt <= cursor or len(rows) < 1000:
                break
            cursor = nxt
    return total


def check_quality(symbol: str, timeframe: str) -> list[dict]:
    with db.connect() as conn:
        df = db.load_ohlcv(conn, symbol, timeframe)
        issues = validate_ohlcv(df, timeframe)
        for i in issues:
            conn.execute(
                "INSERT INTO data_quality_log (symbol, timeframe, issue, detail) VALUES (%s,%s,%s,%s)",
                (symbol, timeframe, i["issue"], json.dumps(i)),
            )
    return issues


def repair_gaps(client: BinanceClient, symbol: str, timeframe: str) -> int:
    """Re-download ranges around reported gaps. Gaps that Binance itself has
    (exchange downtime) stay gaps and remain logged."""
    fixed = 0
    for issue in check_quality(symbol, timeframe):
        if issue["issue"] != "missing_candles":
            continue
        start = datetime.fromisoformat(issue["after"])
        end = start + timedelta(milliseconds=TF_MS[timeframe] * (issue["missing"] + 2))
        fixed += backfill_klines(client, symbol, timeframe, start, end, resume=False)
    return fixed
