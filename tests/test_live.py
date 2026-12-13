"""Live paper trading in the browser: catching up later must give the same trades as running non-stop."""
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "web"), str(ROOT / "tests")]

import runner  # noqa: E402
from synth import make_ohlcv  # noqa: E402

START = "2026-10-04"
FROZEN = {}


def _rows(df):
    out = []
    for t, r in df.iterrows():
        ot = int(t.value // 10**6)
        out.append([ot, str(r.open), str(r.high), str(r.low), str(r.close), str(r.volume), ot + 900_000 - 1,
                    str(r.quote_volume), int(r.trades), str(r.taker_buy_base), str(r.taker_buy_quote), "0"])
    return out


def _load(until: pd.Timestamp):
    runner.clear()
    runner._FEAT_CACHE.clear()
    for i, (sym, px) in enumerate((("BTCUSDT", 60_000.0), ("ETHUSDT", 3_000.0))):
        if sym not in FROZEN:
            FROZEN[sym] = make_ohlcv(96 * 60, seed=21 + i, start=START, price=px)
        runner.live_set_klines(sym, json.dumps(_rows(FROZEN[sym])), int(until.value // 10**6))


def _run(until: pd.Timestamp, strategy="trend"):
    _load(until)
    return json.loads(runner.run_live(json.dumps({"start": "2026-11-01 00:00", "active_strategy": strategy,
                                                  "starting_equity": 10_000})))


def test_unfinished_candle_is_ignored():
    until = pd.Timestamp("2026-11-20 10:07", tz="UTC")
    _load(until)
    assert runner.DATA["BTCUSDT"].index[-1] == pd.Timestamp("2026-11-20 09:45", tz="UTC")


def test_catching_up_later_gives_the_same_closed_trades():
    early = _run(pd.Timestamp("2026-11-18 13:00", tz="UTC"))
    late = _run(pd.Timestamp("2026-11-28 13:00", tz="UTC"))
    assert early["trades"], "the test needs some trades"
    # every trade that had closed by the earlier visit is identical in the later catch-up
    assert late["trades"][:len(early["trades"])] == early["trades"]
    # and a position open at the earlier visit is either still open or closed later, never rewritten
    for p in early["open_positions"]:
        later = [t for t in late["trades"][len(early["trades"]):] if t["symbol"] == p["symbol"]]
        still = [q for q in late["open_positions"] if q["symbol"] == p["symbol"]]
        assert (later and later[0]["entry_time"] == p["entry_time"]) or \
               (still and still[0]["entry_time"] == p["entry_time"])


def test_open_positions_stay_open_and_are_marked_to_market():
    for until in pd.date_range("2026-11-10 06:00", periods=40, freq="7h", tz="UTC"):
        out = _run(until)
        assert all(t["reason"] != "end_of_data" for t in out["trades"])
        if out["open_positions"]:
            p = out["open_positions"][0]
            assert p["stop"] and p["last_price"] > 0 and p["bars_held"] >= 1
            return
    raise AssertionError("no open position found at any sampled time")


def test_right_after_start_it_waits_for_the_first_candle():
    _load(pd.Timestamp("2026-11-20 10:07", tz="UTC"))
    out = json.loads(runner.run_live(json.dumps({"start": "2026-11-20T10:00:00Z", "active_strategy": "trend",
                                                 "starting_equity": 10_000})))
    assert out["waiting"] and out["equity_now"] == 10_000 and out["market"]["BTCUSDT"]["regime"]


def test_new_candles_are_merged_with_what_was_loaded_before():
    until = pd.Timestamp("2026-11-28 13:00", tz="UTC")
    _load(until)
    full = len(runner.DATA["BTCUSDT"])
    tail = _rows(FROZEN["BTCUSDT"].loc["2026-11-28":])
    runner.live_set_klines("BTCUSDT", json.dumps(tail), int(pd.Timestamp("2026-11-29 13:00", tz="UTC").value // 10**6))
    df = runner.DATA["BTCUSDT"]
    assert df.index[0] == FROZEN["BTCUSDT"].index[0]          # history kept
    assert len(df) == full + 96 and df.index.is_unique         # one more day appended, no duplicates
