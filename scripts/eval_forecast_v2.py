#!/usr/bin/env python3
"""Read-only VPS benchmark: сравнивает v1 (forecast.py) и v2 Variant B (forecast_v2.py).

Запуск на VPS (где есть scikit-learn и снимок SQLite):
  SNAPSHOT=/path/to/history.sqlite PYTHONPATH=src TZ=UTC \
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
    python3 scripts/eval_forecast_v2.py
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date
from pathlib import Path

from avia import forecast as f
from avia import forecast_training as ft
from avia import forecast_v2 as v2
from avia.history import PriceHistory


class ReadOnlySnapshot(PriceHistory):
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()

    def _connect(self):
        return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)

    def rebuild_all_route_daily(self):
        pass


def _system_risk(rows, verdicts, fallback_actions):
    w = v2.flight_weights(rows)
    total_w = sum(w)
    risk = 0.0
    strong_w = 0.0
    for o, verdict, fb, wi in zip(rows, verdicts, fallback_actions, w):
        buy, wait = v2.regret_costs(o)
        if verdict == "wait":
            strong_w += wi
            risk += wi * wait
        elif verdict == "buy":
            strong_w += wi
            risk += wi * buy
        else:
            risk += wi * (wait if fb else buy)
    return {
        "risk_pct": round(risk / total_w, 4) if total_w > 0 else None,
        "strong_coverage": round(strong_w / total_w, 4) if total_w > 0 else 0.0,
    }


def evaluate_week(history: ReadOnlySnapshot, today: date, horizon: int = 7) -> dict:
    import numpy as np

    rows = f.prepare_dataset(history, today, horizon_days=horizon)
    train, test = f._split_horizon(rows, today, horizon)
    if not train or not test:
        return {"today": today.isoformat(), "status": "insufficient_data",
                "train_rows": len(train), "test_rows": len(test)}

    folds = f._folds(train)
    rules = f._rules(test)
    buy_actions = [0] * len(test)
    wait_actions = [1] * len(test)

    out: dict = {
        "today": today.isoformat(),
        "train_rows": len(train),
        "test_rows": len(test),
        "test_unique_flights": len({o.departure_key for o in test}),
        "baselines": {
            "always_buy": ft.compute_metrics(test, buy_actions),
            "always_wait": ft.compute_metrics(test, wait_actions),
            "rules": ft.compute_metrics(test, rules),
            "prior_brier": ft.prior_baseline_brier(train, test),
        },
    }

    # v1 boosting
    cal_v1, _ = ft.train_candidate("boosting", train, folds)
    probs_v1 = cal_v1.probabilities(test)
    dec_v1 = probs_v1 >= cal_v1.threshold
    out["v1_boosting"] = {
        "threshold": cal_v1.threshold,
        "metrics": ft.compute_metrics(test, dec_v1, probs_v1),
        "diagnostics": ft.summarize_decisions(test, dec_v1, probs_v1),
    }

    # v2 Variant A (calibrated drop classifier + monotonic + PriorShift)
    bundle_a = v2.train_v2_variant_a(train)
    enc_a = bundle_a["route_encoder"]
    cols_a = bundle_a["active_cols"]
    X_test_a = np.asarray([v2.extract_features_v2(o, route_encoder=enc_a) for o in test], dtype=float)[:, cols_a]
    raw_a = bundle_a["model"].predict_proba(X_test_a)[:, 1].tolist()
    probs_a = bundle_a["calibrator"].transform(raw_a)
    dec_a = [p >= bundle_a["threshold"] for p in probs_a]
    out["v2_prob_variant_a"] = {
        "n_iter": bundle_a["n_iter"],
        "active_features": len(cols_a),
        "threshold": bundle_a["threshold"],
        "prior_shift": round(bundle_a["calibrator"].shift, 4),
        "metrics": ft.compute_metrics(test, dec_a, probs_a),
        "diagnostics": ft.summarize_decisions(test, dec_a, probs_a),
    }

    # v2 Variant B (boosting + linear)
    for kind in ("boosting", "linear"):
        bundle = v2.train_v2_variant_b(train, kind=kind)
        enc = bundle["route_encoder"]
        cols = bundle["active_cols"]
        X_test = np.asarray([v2.extract_features_v2(o, route_encoder=enc) for o in test], dtype=float)[:, cols]
        preds = bundle["model"].predict(X_test).tolist()
        policy = bundle["policy"]
        verdicts = policy.decide_batch(preds)
        out[f"v2_regret_{kind}"] = {
            "n_iter": bundle["n_iter"],
            "active_features": len(cols),
            "abstain_band": [policy.abstain_buy, policy.abstain_wait],
            "system_with_rules_fallback": _system_risk(test, verdicts, rules),
            "system_with_buy_fallback": _system_risk(test, verdicts, buy_actions),
            "counts": {k: verdicts.count(k) for k in ("buy", "hold", "wait")},
            "pareto": v2.selective_pareto(test, preds, n_resamples=1000),
        }
    return out


def main() -> None:
    snap_path = os.environ.get("SNAPSHOT")
    if not snap_path:
        raise SystemExit("Укажите путь к копии SQLite через SNAPSHOT=/path/to/history.sqlite")
    raw_days = os.environ.get("EVAL_DATES", "2026-12-11,2026-12-18,2026-12-25")
    history = ReadOnlySnapshot(snap_path)
    results = [evaluate_week(history, date.fromisoformat(d.strip())) for d in raw_days.split(",") if d.strip()]
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
