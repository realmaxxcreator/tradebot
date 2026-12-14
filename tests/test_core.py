"""Unit tests: features (no look-ahead), regime, strategies, risk engine, exits, backtest timing."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tradebot.backtest import run_backtest
from tradebot.config import Settings
from tradebot.engine import Position, check_exit_on_bar, close_pnl
from tradebot.features import align_htf, atr, build, compute_features, rsi
from tradebot.risk import OpenExposure, RiskEngine, SymbolFilters
from tradebot.strategies import REGISTRY, get_strategy

from synth import make_ohlcv, resample_1h

S = Settings(database_url="postgresql://unused")
UTC = timezone.utc


# ------------------------------------------------------------------ features
def test_features_do_not_use_future_data():
    df = make_ohlcv(1500, seed=3)
    full = compute_features(df)
    cut = 1200
    partial = compute_features(df.iloc[:cut])
    cols = ["ema20", "ema50", "atr", "adx", "rsi", "bb_up", "dc_high", "rel_volume", "atr_rank"]
    pd.testing.assert_frame_equal(full.iloc[:cut][cols], partial[cols])


def test_donchian_excludes_current_candle():
    df = make_ohlcv(100, seed=4)
    f = compute_features(df)
    i = 50
    assert f["dc_high"].iloc[i] == df["high"].iloc[i - 20:i].max()


def test_htf_alignment_has_no_lookahead():
    df = make_ohlcv(800, seed=5)
    h = resample_1h(df)
    out = build(df, h, "15m", "1h")
    # The 15m candle opened 10:00 is decided at 10:15. The 1h candle 10:00-11:00 is not closed yet,
    # so the row must carry the 09:00 candle's close.
    t = out.index[out.index.hour == 10][0]
    assert t.minute == 0
    prev_hour = h.loc[t - pd.Timedelta(hours=1), "close"]
    assert out.loc[t, "htf_close"] == pytest.approx(prev_hour)
    # The 10:45 candle is decided at 11:00: the 10:00 hour candle is now complete.
    t2 = t + pd.Timedelta(minutes=45)
    assert out.loc[t2, "htf_close"] == pytest.approx(h.loc[t, "close"])


def test_rsi_and_atr_reference_values():
    close = pd.Series([44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89,
                       46.03, 45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64])
    r = rsi(close, 14)
    # Wilder's worked example: avg gain 0.2386, avg loss 0.0996 over the first 14 changes -> RSI 70.46
    assert r.iloc[:14].isna().all()
    assert r.iloc[14] == pytest.approx(70.46, abs=0.02)
    df = pd.DataFrame({"high": [10, 11, 12, 11, 13.0] * 4, "low": [9, 10, 10, 9, 11.0] * 4,
                       "close": [9.5, 10.5, 11, 10, 12.0] * 4})
    a = atr(df, 14)
    assert a.iloc[:13].isna().all() and a.iloc[-1] > 0


# ------------------------------------------------------------------ strategies
def test_strategies_reject_incompatible_regime():
    row = {"close": 100, "low": 99, "high": 101, "ema20": 99.5, "ema50": 99, "ema200": 98, "rsi": 50,
           "atr": 1, "adx": 10, "atr_rank": 0.5, "bar_range_atr": 1, "htf_close": 100, "htf_ema50": 99,
           "htf_ema200": 98}
    # adx 10 => range regime: trend strategy must not trade
    assert get_strategy("trend").generate(row) is None


def test_trend_long_signal_has_valid_stop_and_target():
    row = {"close": 100, "low": 99, "high": 101, "ema20": 99.5, "ema50": 99, "ema200": 98, "rsi": 50,
           "atr": 1, "adx": 30, "atr_rank": 0.5, "bar_range_atr": 1, "htf_close": 100, "htf_ema50": 99,
           "htf_ema200": 98}
    sig = get_strategy("trend").generate(row)
    assert sig and sig.direction == "LONG" and sig.stop == pytest.approx(98.5) and sig.target == pytest.approx(103)


def test_unstable_regime_blocks_everything():
    row = {"close": 100, "low": 90, "high": 110, "ema20": 99.5, "ema50": 99, "ema200": 98, "rsi": 20,
           "atr": 1, "adx": 30, "atr_rank": 0.99, "bar_range_atr": 8, "bb_lo": 101, "bb_up": 105, "bb_mid": 103,
           "htf_close": 100, "htf_ema50": 99, "htf_ema200": 98}
    for name in REGISTRY:
        assert get_strategy(name).generate(row) is None


# ------------------------------------------------------------------ risk engine
NOON = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def test_position_size_respects_risk_and_stop_distance():
    r = RiskEngine(S, now=NOON)
    d = r.evaluate(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_500, now=NOON, open_exposure=[],
                   filters=SymbolFilters(0.001, 0.001, 5, 0.1))
    assert d.approved
    assert d.risk_amount <= S.starting_equity * S.risk_per_trade + 1e-9
    d2 = r.evaluate(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_000, now=NOON, open_exposure=[],
                    filters=SymbolFilters(0.001, 0.001, 5, 0.1))
    assert d2.qty < d.qty  # wider stop -> smaller size


def test_leverage_cap_limits_size():
    r = RiskEngine(S, now=NOON)
    # Very tight stop would imply a huge size; leverage cap must bind (2x equity).
    d = r.evaluate(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_995, now=NOON, open_exposure=[],
                   filters=SymbolFilters(0.001, 0.001, 5, 0.1))
    assert d.qty * 50_000 <= S.max_leverage * S.starting_equity + 1e-6


@pytest.mark.parametrize("kw,reason", [
    (dict(stop=50_100), "wrong side"),
    (dict(data_age_s=999), "stale"),
    (dict(now=datetime(2026, 1, 5, 23, 0, tzinfo=UTC)), "cutoff"),
    (dict(open_exposure=[OpenExposure("ETHUSDT", "LONG", 1000)]), "correlated"),
    (dict(open_exposure=[OpenExposure("BTCUSDT", "SHORT", 1000)]), "already open"),
])
def test_risk_rejections(kw, reason):
    r = RiskEngine(S, now=NOON)
    args = dict(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_500, now=NOON, open_exposure=[])
    args.update(kw)
    d = r.evaluate(**args)
    assert not d.approved and reason in d.reason


def test_daily_loss_and_consecutive_loss_limits():
    r = RiskEngine(S, now=NOON)
    r.on_trade_closed(-40, NOON)
    r.on_trade_closed(-40, NOON)
    assert not r.state.disabled_until_next_day
    r.on_trade_closed(-40, NOON)  # 3rd consecutive loss
    assert r.state.disabled_until_next_day
    d = r.evaluate(symbol="BTCUSDT", direction="LONG", entry=50_000, stop=49_500, now=NOON, open_exposure=[])
    assert not d.approved
    r.roll(datetime(2026, 1, 6, 1, 0, tzinfo=UTC))  # next day re-enables, losses are NOT erased
    assert not r.state.disabled_until_next_day and r.state.equity == S.starting_equity - 120


def test_drawdown_halt_requires_manual_reset():
    r = RiskEngine(S, now=NOON)
    r.on_trade_closed(-600, NOON)  # > 5 % drawdown
    assert r.state.halted
    r.roll(datetime(2026, 1, 7, 1, tzinfo=UTC))
    assert r.state.halted  # a new day does not clear it
    r.manual_reset()
    assert not r.state.halted


# ------------------------------------------------------------------ exits
def test_stop_wins_when_both_hit_in_same_candle():
    p = Position("BTCUSDT", "LONG", "t", 1, 100, 98, 104, NOON, 0, 10)
    assert check_exit_on_bar(p, 100, 105, 97) == ("stop", 98)


def test_gap_through_stop_fills_at_open():
    p = Position("BTCUSDT", "SHORT", "t", 1, 100, 102, 96, NOON, 0, 10)
    assert check_exit_on_bar(p, 103, 104, 101) == ("stop", 103)


def test_net_pnl_includes_costs():
    p = Position("BTCUSDT", "LONG", "t", 1, 100, 98, 104, NOON, 0.05, 10)
    r = close_pnl(p, 100, S)  # flat price -> must be a loss after fees+slippage
    assert r["net"] < 0


# ------------------------------------------------------------------ backtest timing
def test_backtest_enters_on_next_candle_open():
    feats = {}
    for i, sym in enumerate(["BTCUSDT", "ETHUSDT"]):
        df = make_ohlcv(3000, seed=10 + i, price=50_000 if i == 0 else 3_000)
        feats[sym] = build(df, resample_1h(df), "15m", "1h")
    res = run_backtest(feats, get_strategy("trend"), S)
    assert len(res.trades) > 0
    for t in res.trades.itertuples():
        # entry_time is always a candle OPEN (not the signal candle's close used for the decision)
        assert t.entry_time.minute % 15 == 0
        raw_open = feats[t.symbol].loc[pd.Timestamp(t.entry_time), "open"]
        k = S.slippage_bps / 10_000
        expected = raw_open * (1 + k) if t.side == "LONG" else raw_open * (1 - k)
        assert t.entry_price == pytest.approx(expected)
    # never hold through the daily cutoff
    for t in res.trades.itertuples():
        assert t.exit_time.date() == t.entry_time.date() or t.exit_reason in ("daily_cutoff", "end_of_data")
    # never two same-direction positions in BTC and ETH at once
    tr = res.trades
    for a in tr.itertuples():
        overlap = tr[(tr.symbol != a.symbol) & (tr.side == a.side) & (tr.entry_time < a.exit_time) & (tr.exit_time > a.entry_time)]
        assert overlap.empty
    assert res.metrics["total_fees"] > 0


# ------------------------------------------------------------------ fs-2.0 features, D/E/F, walk-forward
def test_all_feature_columns_are_free_of_lookahead():
    df = make_ohlcv(1600, seed=8)
    full, part = compute_features(df), compute_features(df.iloc[:1300])
    for c in part.columns:
        a, b = full[c].iloc[:1300].to_numpy(dtype=float), part[c].to_numpy(dtype=float)
        assert np.allclose(np.nan_to_num(a, nan=-9e9), np.nan_to_num(b, nan=-9e9)), c


def test_swings_are_only_known_after_confirmation():
    from tradebot.features import market_structure
    idx = pd.date_range("2026-01-01", periods=12, freq="15min", tz="UTC")
    high = [1, 2, 3, 9, 3, 2, 1, 1, 1, 1, 1, 1.0]
    df = pd.DataFrame({"high": high, "low": [x - 0.5 for x in high], "close": high}, index=idx)
    ms = market_structure(df, k=3)
    assert np.isnan(ms["swing_high"].iloc[5])          # pivot at bar 3 not yet confirmed at bar 5
    assert ms["swing_high"].iloc[6] == 9               # confirmed after 3 more bars


def test_derivatives_are_aligned_to_decision_time():
    from tradebot.features import derivatives_features
    idx = pd.date_range("2026-01-01", periods=4, freq="15min", tz="UTC")
    oi = pd.Series([100.0, 200.0], index=pd.to_datetime(["2026-01-01 00:14", "2026-01-01 00:16"], utc=True))
    out = derivatives_features(idx, "15m", oi=oi)
    # candle 00:00 is decided at 00:15: the 00:16 value must not be visible yet
    assert out["oi"].iloc[0] == 100.0 and out["oi"].iloc[1] == 200.0


def test_new_strategies_and_parameters():
    from tradebot.strategies import REGISTRY
    assert {"momentum", "order_flow", "hybrid"} <= set(REGISTRY)
    st = get_strategy("trend", stop_atr=2.0, reward_risk=3.0)
    row = {"close": 100, "low": 99, "high": 101, "ema20": 99.5, "ema50": 99, "ema200": 98, "rsi": 50, "atr": 1,
           "adx": 30, "atr_rank": 0.5, "bar_range_atr": 1, "htf_close": 100, "htf_ema50": 99, "htf_ema200": 98}
    sig = st.generate(row)
    assert sig.stop == pytest.approx(98.0) and sig.target == pytest.approx(106.0) and "+" in st.version
    hy = get_strategy("hybrid").generate(row)
    assert hy is not None and hy.reason.startswith("trend:")
    with pytest.raises(ValueError):
        get_strategy("trend", nonsense=1)


def test_order_flow_needs_book_agreement_when_available():
    base = {"close": 100, "taker_imbalance": 0.3, "taker_imb_3": 0.2, "close_pos": 0.9, "rel_volume": 2, "atr": 1,
            "adx": 30, "ema50": 99, "ema200": 98, "atr_rank": 0.5, "bar_range_atr": 1}
    st = get_strategy("order_flow")
    assert st.generate(base).direction == "LONG"
    assert st.generate({**base, "book_imbalance": -0.4}) is None   # book disagrees


def test_walk_forward_trades_only_after_training_windows():
    from tradebot.research import walk_forward
    feats = {}
    for i, sym in enumerate(["BTCUSDT", "ETHUSDT"]):
        df = make_ohlcv(96 * 75, seed=30 + i, price=50_000 if i == 0 else 3_000)
        feats[sym] = build(df, resample_1h(df), "15m", "1h")
    w = walk_forward(S, feats, {}, "trend", train_days=30, test_days=15, min_train_trades=5)
    assert w["aggregate"]["folds"] >= 2
    for f in w["folds"]:
        if f.get("params"):
            assert f["test_window"][0] >= f["train"][1]       # test strictly after train


def test_alerter_dedupes_and_redacts():
    from tradebot.ops import Alerter, redact
    sent = []
    s2 = Settings(database_url="x", alert_webhook_url="https://example.test/hook")
    a = Alerter(s2, transport=lambda url, payload: sent.append(payload))
    assert a.send("critical", "halt") and not a.send("critical", "halt")
    assert len(sent) == 1
    assert "abcdef123456789012" not in redact("api_key=abcdef123456789012 signature=0123456789abcdef0123")


def test_trailing_stop_only_moves_in_the_trades_favour():
    from tradebot.engine import Position, trail_stop
    from datetime import datetime, timezone
    p = Position("BTCUSDT", "LONG", "t", 1.0, 100.0, 95.0, None, datetime.now(timezone.utc), 0.0, 96)
    trail_stop(p, high=104.0, low=99.0, atr=1.0, trail_atr=3.0)
    assert p.stop == 101.0                       # 104 - 3 x 1
    trail_stop(p, high=102.0, low=98.0, atr=1.0, trail_atr=3.0)
    assert p.stop == 101.0                       # a lower high never loosens the stop
    s = Position("BTCUSDT", "SHORT", "t", 1.0, 100.0, 105.0, None, datetime.now(timezone.utc), 0.0, 96)
    trail_stop(s, high=101.0, low=96.0, atr=1.0, trail_atr=3.0)
    assert s.stop == 99.0


def test_cooldown_blocks_re_entry_after_a_trade():
    from tradebot.strategies import get_strategy
    s = Settings(database_url="x", symbols=["BTCUSDT"], max_drawdown=0.99, max_daily_loss=0.99,
                 max_weekly_loss=0.99, max_consecutive_losses=1000)
    df = make_ohlcv(96 * 40, seed=5)
    f = {"BTCUSDT": build(df, resample_1h(df), "15m", "1h")}
    free = get_strategy("breakout")
    cool = get_strategy("breakout"); cool.cooldown_bars = 96
    a = run_backtest(f, free, s).trades
    b = run_backtest(f, cool, s).trades
    assert len(b) < len(a)
    gaps = (pd.to_datetime(b.entry_time.iloc[1:].values) - pd.to_datetime(b.exit_time.iloc[:-1].values))
    assert (gaps >= pd.Timedelta(hours=24) - pd.Timedelta(minutes=15)).all()


def test_aggressive_profile_is_paper_only_and_capped():
    Settings(database_url="x", risk_profile="aggressive", max_leverage=10, risk_per_trade=0.02)
    with pytest.raises(Exception):
        Settings(database_url="x", max_leverage=5)                       # standard profile stays at 2x
    with pytest.raises(Exception):
        Settings(database_url="x", risk_per_trade=0.02)                  # >1% needs the aggressive profile
    with pytest.raises(Exception):
        Settings(database_url="x", risk_profile="aggressive", max_leverage=11)
    with pytest.raises(Exception):
        Settings(database_url="x", mode="testnet", risk_profile="aggressive",
                 binance_base_url="https://demo-fapi.binance.com")       # never on testnet (or live)


def test_daily_profit_target_stops_trading_for_the_day():
    s = Settings(database_url="x", risk_profile="aggressive", risk_per_trade=0.02, max_leverage=10,
                 daily_profit_target=0.025)
    now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    eng = RiskEngine(s, now=now)
    eng.on_trade_closed(+150.0, now)
    assert not eng.state.disabled_until_next_day
    eng.on_trade_closed(+120.0, now)                                       # +270 > 2.5% of 10,000
    assert eng.state.disabled_until_next_day
    assert eng.state.events[-1]["kind"] == "daily_target_reached"


def test_owner_strategies_and_gold_run_on_sample_data():
    from tradebot.strategies import REGISTRY
    from tradebot.features import FEATURE_SET_VERSION
    assert FEATURE_SET_VERSION == "fs-2.2"
    for name in ("trend_pullback", "session_breakout", "range_fade", "swing", "smc"):
        assert name in REGISTRY
    sys_path = __import__("sys").path
    sys_path.insert(0, "web")
    import runner, json
    runner.load_sample(60)
    runner.DATA["XAUUSDT"] = runner.DATA["ETHUSDT"].copy()   # stand-in candles: checks the gold wiring only
    runner.DATA_SOURCE["XAUUSDT"] = "sample"
    for name in ("smc", "swing", "trend_pullback"):
        out = json.loads(runner.run_replay(json.dumps({"active_strategy": name, "days": 20, "symbols": ["XAUUSDT"]})))
        assert out["symbols"] == ["XAUUSDT"]
