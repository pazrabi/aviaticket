"""Обучение, калибровка и оценка стратегии покупки на уже разделённых по времени данных."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from .forecast_features import Observation, extract_features


def weights(rows: list[Observation]) -> list[float]:
    """Равный вес вылетов. Средний вес строки равен единице."""
    counts = Counter(o.flight_key for o in rows)
    return [len(rows) / (len(counts) * counts[o.flight_key]) for o in rows]


def _matrix(rows: list[Observation], extra: dict[int, list[float]] | None):
    import numpy as np

    return np.asarray([[o.origin, o.destination, *extract_features(o),
                        *(extra[id(o)] if extra is not None else [])] for o in rows], dtype=object)


def _fit(kind, rows, extra):
    from sklearn.compose import ColumnTransformer
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import OneHotEncoder, StandardScaler

    # Словарь аэропортов обучается отдельно в каждом окне. Новые коды дают нули.
    encoder = ColumnTransformer([
        ("airports", OneHotEncoder(handle_unknown="ignore", max_categories=48, sparse_output=False), [0, 1]),
    ], remainder=StandardScaler() if kind == "logistic" else "passthrough")
    if kind == "logistic":
        clf = LogisticRegression(C=0.1, max_iter=500)
    else:
        clf = HistGradientBoostingClassifier(
            random_state=42, max_depth=3, max_leaf_nodes=8, min_samples_leaf=25,
            max_iter=80, learning_rate=0.05, l2_regularization=5.0, early_stopping=False,
        )
    model = Pipeline([("encoder", encoder), ("clf", clf)])
    model.fit(_matrix(rows, extra), [o.label for o in rows], clf__sample_weight=weights(rows))
    return model


def _costs(row: Observation) -> tuple[float, float]:
    # Оба действия сравниваем с одной и той же минимальной наблюдаемой ценой.
    # При ожидании покупаем при первой скидке >= 5%, иначе на последней проверке.
    best = min(row.min_price, row.subsequent_min)
    return (100 * (row.min_price - best) / row.min_price,
            100 * (row.purchase_price - best) / row.min_price)


def _threshold(rows, probs):
    import numpy as np

    costs = np.asarray([_costs(o) for o in rows])
    w = weights(rows)
    buy, wait = costs.T
    # Дополнительный штраф в размере переплаты, если ожидание обошлось дороже.
    wait = wait + np.maximum(wait - buy, 0)
    candidates = [i / 100 for i in range(5, 101, 5)]

    def risk(t):
        return np.average(np.where(probs >= t, wait, buy), weights=w), -t

    return min(candidates, key=risk)


def compute_metrics(rows, decisions, probs=None):
    """Метрики на одинаковых вылетах с теми же весами для всех стратегий."""
    import numpy as np
    from sklearn.metrics import average_precision_score, log_loss, roc_auc_score

    y = np.asarray([o.label for o in rows])
    p = np.asarray(decisions, dtype=int)
    w = np.asarray(weights(rows))
    tp = w[(y == 1) & (p == 1)].sum()
    buy, wait = np.asarray([_costs(o) for o in rows]).T
    regret = np.where(p, wait, buy)
    premium = np.maximum(regret - buy, 0)
    result = {
        "accuracy": float(np.average(y == p, weights=w)),
        "precision": float(tp / w[p == 1].sum()) if p.any() else 0.0,
        "recall": float(tp / w[y == 1].sum()) if y.any() else 0.0,
        "missed_opportunity_pct": float(np.average(regret, weights=w)),
        "overpayment_pct": float(np.average(premium, weights=w)),
        "risk_pct": float(np.average(regret + premium, weights=w)),
    }
    if probs is not None:
        result.update(
            brier=float(np.average((probs - y) ** 2, weights=w)),
            log_loss=float(log_loss(y, probs, sample_weight=w, labels=[0, 1])),
        )
        if len(set(y)) == 2:
            result.update(
                roc_auc=float(roc_auc_score(y, probs, sample_weight=w)),
                average_precision=float(average_precision_score(y, probs, sample_weight=w)),
            )
    return {key: round(value, 6) for key, value in result.items()}


@dataclass
class CalibratedModel:
    model: Any
    calibrator: Any
    threshold: float

    def probabilities(self, rows, extra=None):
        scores = self.model.decision_function(_matrix(rows, extra))
        return self.calibrator.predict_proba(scores.reshape(-1, 1))[:, 1]

    def evaluate(self, rows, extra=None):
        probs = self.probabilities(rows, extra)
        return compute_metrics(rows, probs >= self.threshold, probs)


def train_candidate(kind, train, folds, extra=None):
    """Сигмоидная калибровка по прогнозам для последующих периодов, без финального теста."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    validation, scores = [], []
    for earlier, later in folds:
        model = _fit(kind, earlier, extra)
        scores.extend(model.decision_function(_matrix(later, extra)))
        validation.extend(later)
    raw = np.asarray(scores).reshape(-1, 1)
    # Выбор алгоритма — по исходным прогнозам из следующих периодов.
    # Не оцениваем калибратор на тех же метках, по которым он был построен.
    uncalibrated = 1 / (1 + np.exp(-np.clip(raw[:, 0], -700, 700)))
    metrics = compute_metrics(validation, uncalibrated >= 0.5, uncalibrated)
    calibrator = LogisticRegression(C=1.0)
    calibrator.fit(raw, [o.label for o in validation], sample_weight=weights(validation))
    probs = calibrator.predict_proba(raw)[:, 1]
    threshold = _threshold(validation, probs)
    return CalibratedModel(_fit(kind, train, extra), calibrator, threshold), metrics
