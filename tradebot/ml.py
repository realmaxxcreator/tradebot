"""Part IX: machine learning as a trade-quality FILTER (meta-labelling), research first.

What it does
- Takes every trade a rule-based strategy made in the backtest and labels it win (net PnL > 0) or loss.
- Features are the feature-store values at the signal candle (known at decision time only).
- Models: logistic regression (baseline), random forest, gradient boosting. No deep learning.
- Validation: chronological purged walk-forward. Training samples whose trade was still open when
  the test window starts are purged, and an embargo after each test window is skipped.
- Reports AUC, Brier score (calibration), a reliability table, permutation feature importance, and
  the decisive number: does filtering improve out-of-sample expectancy versus taking every trade?
- Models are versioned in `ml_models`. A model is only ever used by the trader if an operator
  approves it (`ml-approve`) AND names it in TB_ML_FILTER_MODEL. It can only veto a signal; it can
  never create a trade or bypass the risk engine.
"""
from __future__ import annotations

import hashlib
import json
import math
import warnings
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .backtest import run_backtest
from .config import Settings
from .data.binance import TF_MS
from .features import FEATURE_SET_VERSION
from .strategies import get_strategy, prepare

warnings.filterwarnings("ignore", message="Unknown solver options")

EXCLUDE = {"open", "high", "low", "close", "ema20", "ema50", "ema200", "sma50", "bb_mid", "bb_up", "bb_lo",
           "dc_high", "dc_low", "swing_high", "swing_low", "htf_close", "htf_ema50", "htf_ema200", "vol_sma20",
           "atr", "oi", "decided_at", "bb_width_rank_prev"}


def feature_columns(f: pd.DataFrame) -> list[str]:
    """Scale-free numeric features only (raw prices would leak the price level, not information)."""
    return [c for c in f.columns if c not in EXCLUDE and pd.api.types.is_numeric_dtype(f[c])]


def build_dataset(s: Settings, feats: dict, funding: dict, strategy: str) -> pd.DataFrame:
    res = run_backtest(feats, get_strategy(strategy), s, funding)
    if not len(res.trades):
        return pd.DataFrame()
    bar = pd.Timedelta(milliseconds=TF_MS[s.signal_tf])
    rows = []
    for t in res.trades.itertuples():
        f = prepare(feats[t.symbol])
        sig_bar = pd.Timestamp(t.entry_time) - bar
        if sig_bar not in f.index:
            continue
        x = f.loc[sig_bar, feature_columns(f)].to_dict()
        x.update({"_symbol": t.symbol, "_side": 1.0 if t.side == "LONG" else -1.0, "_t": sig_bar,
                  "_exit": pd.Timestamp(t.exit_time), "_net": t.net_pnl, "y": int(t.net_pnl > 0)})
        rows.append(x)
    df = pd.DataFrame(rows).sort_values("_t").reset_index(drop=True)
    return df


def _models():
    from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    return {
        "logistic": lambda: make_pipeline(SimpleImputer(strategy="median"), StandardScaler(),
                                          LogisticRegression(C=0.5, max_iter=500)),
        "random_forest": lambda: make_pipeline(SimpleImputer(strategy="median"),
                                               RandomForestClassifier(n_estimators=200, min_samples_leaf=10,
                                                                      max_depth=5, random_state=7, n_jobs=1)),
        "gradient_boosting": lambda: make_pipeline(SimpleImputer(strategy="median"),
                                                   GradientBoostingClassifier(n_estimators=150, max_depth=2,
                                                                              learning_rate=0.05, subsample=0.8,
                                                                              random_state=7)),
    }


def purged_folds(df: pd.DataFrame, n_folds: int = 5, embargo: pd.Timedelta = pd.Timedelta(days=1)):
    """Expanding-window chronological folds. Train only on samples whose trade CLOSED before the test
    window starts (purge) and that are at least `embargo` older than it (serial-correlation gap)."""
    n = len(df)
    edges = np.linspace(0, n, n_folds + 2).astype(int)
    for k in range(1, n_folds + 1):
        te0, te1 = edges[k], edges[k + 1]
        test = df.iloc[te0:te1]
        if len(test) < 10:
            continue
        t_start = test["_t"].iloc[0]
        train = df.iloc[:te0]
        train = train[train["_exit"] < t_start]                      # purge: label must end before test
        train = train[train["_t"] < t_start - embargo]               # embargo gap before the test window
        if len(train) < 40 or train["y"].nunique() < 2:
            continue
        yield train, test


def _auc(y, p) -> float | None:
    from sklearn.metrics import roc_auc_score
    return float(roc_auc_score(y, p)) if len(set(y)) == 2 else None


def evaluate(df: pd.DataFrame, n_folds: int = 5, threshold: float = 0.5) -> dict:
    from sklearn.metrics import brier_score_loss
    cols = [c for c in df.columns if not c.startswith("_") and c != "y"]
    out = {}
    for name, make in _models().items():
        preds = []
        for train, test in purged_folds(df, n_folds):
            m = make().fit(train[cols], train["y"])
            p = m.predict_proba(test[cols])[:, 1]
            preds.append(test.assign(p=p))
        if not preds:
            out[name] = {"note": "not enough data for purged walk-forward"}
            continue
        oos = pd.concat(preds)
        take = oos[oos["p"] >= threshold]
        bins = pd.cut(oos["p"], [0, .3, .4, .5, .6, .7, 1.0], include_lowest=True)
        rel = oos.groupby(bins, observed=True).agg(predicted=("p", "mean"), actual=("y", "mean"), n=("y", "size"))
        out[name] = {
            "oos_samples": int(len(oos)), "auc": _auc(oos["y"], oos["p"]),
            "brier": float(brier_score_loss(oos["y"], oos["p"])),
            "base_rate": float(oos["y"].mean()),
            "all_trades_expectancy": float(oos["_net"].mean()),
            "filtered_trades": int(len(take)),
            "filtered_expectancy": float(take["_net"].mean()) if len(take) else None,
            "filtered_net": float(take["_net"].sum()), "all_net": float(oos["_net"].sum()),
            "reliability": [{"bin": str(i), "predicted": round(r.predicted, 3), "actual": round(r.actual, 3),
                             "n": int(r.n)} for i, r in rel.iterrows()],
        }
        o = out[name]
        o["useful"] = bool(o["auc"] and o["auc"] > 0.55 and o["filtered_expectancy"] is not None
                           and o["filtered_expectancy"] > o["all_trades_expectancy"] and o["filtered_trades"] >= 30)
    return out


def importance(df: pd.DataFrame, model_name: str = "gradient_boosting", top: int = 12) -> list[tuple]:
    from sklearn.inspection import permutation_importance
    cols = [c for c in df.columns if not c.startswith("_") and c != "y"]
    cut = int(len(df) * 0.7)
    train, test = df.iloc[:cut], df.iloc[cut:]
    train = train[train["_exit"] < test["_t"].iloc[0]]
    m = _models()[model_name]().fit(train[cols], train["y"])
    r = permutation_importance(m, test[cols], test["y"], n_repeats=5, random_state=7, scoring="roc_auc")
    order = np.argsort(-r.importances_mean)[:top]
    return [(cols[i], round(float(r.importances_mean[i]), 4)) for i in order]


def psi(expected: pd.Series, actual: pd.Series, bins: int = 10) -> float | None:
    """Population stability index: > 0.25 means the live feature distribution drifted a lot."""
    e, a = expected.dropna().to_numpy(), actual.dropna().to_numpy()
    if len(e) < 50 or len(a) < 20:
        return None
    qs = np.unique(np.quantile(e, np.linspace(0, 1, bins + 1)))
    if len(qs) < 3:
        return None
    ec = np.histogram(e, qs)[0] / len(e) + 1e-6
    ac = np.histogram(np.clip(a, qs[0], qs[-1]), qs)[0] / len(a) + 1e-6
    return float(np.sum((ac - ec) * np.log(ac / ec)))


def train_and_register(s: Settings, feats: dict, funding: dict, strategy: str, model_name: str,
                       out_dir: str = "models") -> dict:
    """Evaluate, then fit on all data and save as a CANDIDATE (never approved automatically)."""
    import joblib
    from . import db
    df = build_dataset(s, feats, funding, strategy)
    if len(df) < 100:
        raise SystemExit(f"only {len(df)} trades: not enough to train a filter (need 100+)")
    ev = evaluate(df)
    cols = [c for c in df.columns if not c.startswith("_") and c != "y"]
    model = _models()[model_name]().fit(df[cols], df["y"])
    h = hashlib.sha256(pd.util.hash_pandas_object(df[cols + ["y"]], index=False).values.tobytes()).hexdigest()[:12]
    version = datetime.now(timezone.utc).strftime("%Y%m%d%H%M") + "-" + h[:6]
    Path(out_dir).mkdir(exist_ok=True)
    path = str(Path(out_dir) / f"{strategy}-{model_name}-{version}.joblib")
    joblib.dump({"model": model, "columns": cols, "strategy": strategy, "feature_set": FEATURE_SET_VERSION,
                 "train_stats": {c: df[c].dropna().sample(min(500, df[c].notna().sum()), random_state=1).tolist()
                                 for c in cols}}, path)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO ml_models (name, version, strategy, model_type, feature_set, dataset_hash, params, metrics,"
            " artifact_path) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (f"{strategy}-filter", version, strategy, model_name, FEATURE_SET_VERSION, h,
             json.dumps({"columns": cols}), json.dumps(ev[model_name], default=str), path))
    return {"name": f"{strategy}-filter", "version": version, "path": path, "evaluation": ev[model_name]}


class MLFilter:
    """Loaded by the trader only for an APPROVED model. It can only veto a signal."""

    def __init__(self, path: str, threshold: float):
        import joblib
        obj = joblib.load(path)
        self.model, self.columns, self.threshold = obj["model"], obj["columns"], threshold
        self.strategy, self.feature_set = obj["strategy"], obj["feature_set"]

    def allow(self, row: dict, direction: str) -> tuple[bool, float]:
        x = pd.DataFrame([{c: (row.get(c) if c != "_side" else (1.0 if direction == "LONG" else -1.0))
                           for c in self.columns}])
        x = x.apply(pd.to_numeric, errors="coerce")
        p = float(self.model.predict_proba(x)[:, 1][0])
        return (p >= self.threshold or math.isnan(p)), p


def report_markdown(strategy: str, ev: dict, imp: list[tuple] | None = None) -> str:
    L = [f"# ML trade-quality filter: {strategy}", "",
         "Purged chronological walk-forward. 'Useful' needs AUC > 0.55, higher filtered expectancy than taking "
         "every trade, and at least 30 filtered trades.", "",
         "| Model | OOS samples | AUC | Brier | Base win rate | All trades exp. $ | Filtered trades | Filtered exp. $ | Useful |",
         "|---|---|---|---|---|---|---|---|---|"]
    for n, v in ev.items():
        if "note" in v:
            L.append(f"| {n} | – | – | – | – | – | – | – | {v['note']} |")
            continue
        f = lambda x, d=3: "–" if x is None else f"{x:.{d}f}"  # noqa: E731
        L.append(f"| {n} | {v['oos_samples']} | {f(v['auc'])} | {f(v['brier'])} | {f(v['base_rate'], 2)} | "
                 f"{f(v['all_trades_expectancy'], 2)} | {v['filtered_trades']} | {f(v['filtered_expectancy'], 2)} | "
                 f"{'YES' if v['useful'] else 'no'} |")
    if imp:
        L += ["", "Top features (permutation importance, AUC drop):", ""] + [f"- {c}: {v}" for c, v in imp]
    L += ["", "A useful model is only a candidate. It needs paper trading and explicit approval (spec 9.4)."]
    return "\n".join(L)
