"""Обучение, калибровка и оценка стратегии покупки на уже разделённых по времени данных."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from .forecast_features import Observation, extract_features


def weights(rows: list[Observation]) -> list[float]:
    """Равный вес вылетов. Средний вес строки равен единице."""
    counts = Counter(o.departure_key for o in rows)
    return [len(rows) / (len(counts) * counts[o.departure_key]) for o in rows]


def _fit_weights(rows):
    # При равных весах обычные процентили дают ту же разбивку гораздо быстрее.
    w = weights(rows)
    return None if min(w) == max(w) else w


def _matrix(rows: list[Observation], extra: dict[int, list[float]] | None):
    import numpy as np

    return np.asarray([[o.origin, o.destination, *extract_features(o),
                        *(extra[id(o)] if extra is not None else [])] for o in rows], dtype=object)


def _encoder(*, scale=False):
    from sklearn.compose import ColumnTransformer
    from sklearn.preprocessing import OneHotEncoder, StandardScaler

    # Словарь аэропортов обучается отдельно в каждом окне. Новые коды дают нули.
    return ColumnTransformer([
        ("airports", OneHotEncoder(handle_unknown="ignore", max_categories=48, sparse_output=False), [0, 1]),
    ], remainder=StandardScaler() if scale else "passthrough")


def _stopping_split(rows):
    """Последняя пятая часть дат внутри обучения. Внешний тест сюда не попадает."""
    days = sorted({o.obs_date for o in rows})
    if len(days) < 3:
        return [], []
    cutoff = days[len(days) * 4 // 5]
    later = [i for i, o in enumerate(rows) if o.obs_date >= cutoff]
    held_out = {rows[i].departure_key for i in later}
    earlier = [i for i, o in enumerate(rows)
               if o.window_end is not None and o.window_end < cutoff and o.departure_key not in held_out]
    return earlier, later


def _best_iteration(estimator, rows, X, y):
    """Ранняя остановка по времени без случайного перемешивания в sklearn."""
    from inspect import signature

    import numpy as np
    from sklearn.base import clone, is_classifier
    from sklearn.metrics import log_loss, mean_pinball_loss, mean_squared_error

    before, after = _stopping_split(rows)
    if (len(before) < 50 or len(after) < 20 or len(set(y[before])) < 2
            or len({rows[i].departure_key for i in after}) < 3):
        return estimator.max_iter

    encoder = _encoder()
    x_train = encoder.fit_transform(X[before])
    x_val = encoder.transform(X[after])
    w_train = _fit_weights([rows[i] for i in before])
    w_val = _fit_weights([rows[i] for i in after])
    trial = clone(estimator)
    if "X_val" in signature(trial.fit).parameters:
        trial.set_params(early_stopping=True, scoring="loss", n_iter_no_change=15, tol=1e-6)
        trial.fit(x_train, y[before], sample_weight=w_train, X_val=x_val, y_val=y[after],
                  sample_weight_val=w_val)
        # Нулевая итерация — прогноз одной константой.
        return int(np.argmax(trial.validation_score_[1:])) + 1

    # Старые версии sklearn не принимают X_val. Выбираем число деревьев
    # по последовательным прогнозам без повторной разбивки признаков на интервалы.
    trial.set_params(early_stopping=False).fit(x_train, y[before], sample_weight=w_train)
    classification = is_classifier(trial)
    stages = trial.staged_predict_proba(x_val) if classification else trial.staged_predict(x_val)
    best_loss, best_iter = float("inf"), estimator.max_iter
    for step, predictions in enumerate(stages, 1):
        if classification:
            loss = log_loss(y[after], predictions, labels=[0, 1], sample_weight=w_val)
        elif trial.loss == "quantile":
            loss = mean_pinball_loss(y[after], predictions, alpha=trial.quantile, sample_weight=w_val)
        else:
            loss = mean_squared_error(y[after], predictions, sample_weight=w_val)
        if loss < best_loss - 1e-6:
            best_loss, best_iter = loss, step
        elif step - best_iter >= 15:
            break
    return best_iter


def fit_boosting(estimator, rows, y, extra=None):
    import numpy as np
    from sklearn.pipeline import Pipeline

    X = _matrix(rows, extra)
    estimator.set_params(max_bins=64)
    steps = _best_iteration(estimator, rows, X, np.asarray(y))
    # После выбора числа деревьев переобучаемся на всех доступных прошлых данных.
    estimator.set_params(max_iter=steps, early_stopping=False)
    model = Pipeline([("encoder", _encoder()), ("clf", estimator)])
    return model.fit(X, y, clf__sample_weight=_fit_weights(rows))


def _fit(kind, rows, extra):
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    y = [o.label for o in rows]
    if kind == "logistic":
        model = Pipeline([("encoder", _encoder(scale=True)), ("clf", LogisticRegression(C=0.1, max_iter=500))])
        return model.fit(_matrix(rows, extra), y, clf__sample_weight=_fit_weights(rows))
    return fit_boosting(HistGradientBoostingClassifier(
        random_state=42, max_depth=3, max_leaf_nodes=8, min_samples_leaf=25,
        max_iter=80, learning_rate=0.05, l2_regularization=5.0,
    ), rows, y, extra)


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


def constant_strategy_flag(decisions) -> str | None:
    """Определяет, выродились ли решения в константную стратегию."""
    flags = [int(bool(d)) for d in decisions]
    if not flags:
        return None
    if all(d == 1 for d in flags):
        return "always_wait"
    if all(d == 0 for d in flags):
        return "always_buy"
    return None


def prior_baseline_brier(train_rows, test_rows) -> float | None:
    """Brier score константного прогноза, равного взвешенной доле скидок в обучении."""
    if not train_rows or not test_rows:
        return None
    w_train = weights(train_rows)
    total_w = sum(w_train)
    if total_w <= 0:
        return None
    prior = sum(w * o.label for w, o in zip(w_train, train_rows)) / total_w
    w_test = weights(test_rows)
    total_test_w = sum(w_test)
    if total_test_w <= 0:
        return None
    return round(sum(w * (prior - o.label) ** 2 for w, o in zip(w_test, test_rows)) / total_test_w, 6)


def _weighted_quantile(values: list[float], sample_w: list[float], q: float) -> float:
    pairs = sorted(zip(values, sample_w), key=lambda item: item[0])
    total = sum(sample_w)
    if total <= 0:
        return 0.0
    threshold = q * total
    acc = 0.0
    for val, w in pairs:
        acc += w
        if acc >= threshold:
            return float(val)
    return float(pairs[-1][0])


def summarize_decisions(rows, decisions, probs=None) -> dict[str, Any]:
    """Компактная диагностика решений и денежного риска без зависимости от sklearn."""
    if not rows:
        return {"rows": 0, "unique_flights": 0, "top_flight_share": 0.0,
                "buy_count": 0, "wait_count": 0, "constant_strategy": None}
    flags = [int(bool(d)) for d in decisions]
    counts = Counter(o.departure_key for o in rows)
    n = len(rows)
    w = weights(rows)
    total_w = sum(w)
    savings_rub = []
    overpayments = []
    spikes_10 = 0.0
    for o, d, weight in zip(rows, flags, w):
        chosen = o.purchase_price if (d == 1 and o.purchase_price is not None) else o.min_price
        adults = max(1, o.adults)
        savings_rub.append((o.min_price - chosen) / adults)
        over_pct = 100.0 * max(chosen - o.min_price, 0) / o.min_price
        overpayments.append(over_pct)
        if d == 1 and chosen > o.min_price * 1.10:
            spikes_10 += weight
    result: dict[str, Any] = {
        "rows": n,
        "unique_flights": len(counts),
        "top_flight_share": round(max(counts.values()) / n, 4),
        "buy_count": flags.count(0),
        "wait_count": flags.count(1),
        "constant_strategy": constant_strategy_flag(flags),
        "mean_savings_rub": round(sum(s * weight for s, weight in zip(savings_rub, w)) / total_w, 1),
        "median_savings_rub": round(_weighted_quantile(savings_rub, w, 0.5), 1),
        "p95_overpayment_pct": round(_weighted_quantile(overpayments, w, 0.95), 2),
        "spike_over_10_pct": round(100.0 * spikes_10 / total_w, 2),
    }
    if probs is not None:
        probs_list = [float(p) for p in probs]
        result.update(
            prob_min=round(min(probs_list), 4),
            prob_mean=round(sum(p * weight for p, weight in zip(probs_list, w)) / total_w, 4),
            prob_max=round(max(probs_list), 4),
        )
    return result


def compute_metrics(rows, decisions, probs=None):
    """Метрики на одинаковых вылетах с теми же весами для всех стратегий."""
    import numpy as np
    from sklearn.metrics import (
        auc,
        average_precision_score,
        log_loss,
        precision_recall_curve,
        roc_auc_score,
    )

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
            precision, recall, _ = precision_recall_curve(y, probs, sample_weight=w)
            result.update(
                roc_auc=float(roc_auc_score(y, probs, sample_weight=w)),
                pr_auc=float(auc(recall, precision)),
                average_precision=float(average_precision_score(y, probs, sample_weight=w)),
            )
    return {key: round(value, 6) for key, value in result.items()}


class IdentityCalibrator:
    """Тождественная калибровка (sigmoid без пережатия Platt между разными числами деревьев)."""

    def predict_proba(self, scores):
        import numpy as np

        arr = np.asarray(scores, dtype=float).reshape(-1)
        probs = 1.0 / (1.0 + np.exp(-np.clip(arr, -700.0, 700.0)))
        return np.column_stack([1.0 - probs, probs])


@dataclass
class CalibratedModel:
    model: Any
    calibrator: Any
    threshold: float | None

    def probabilities(self, rows, extra=None):
        scores = self.model.decision_function(_matrix(rows, extra))
        return self.calibrator.predict_proba(scores.reshape(-1, 1))[:, 1]

    def evaluate(self, rows, extra=None):
        if self.threshold is None:
            raise ValueError("Для прогноза роста нет решения о покупке")
        probs = self.probabilities(rows, extra)
        return compute_metrics(rows, probs >= self.threshold, probs)


def train_candidate(kind, train, folds, extra=None, *, probability_only=False, calibration="raw"):
    """Обучает модель и порог по будущим фолдам.

    По умолчанию calibration='raw' (IdentityCalibrator): на 3-недельной абляции
    на реальном снимке Platt ухудшал Brier (+0.047 на 18.12, +0.044 на 25.12)
    и утраивал риск на 18.12 (18.39% vs 5.85% у raw).
    """
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    if calibration not in ("raw", "platt"):
        raise ValueError(f"Неизвестный режим калибровки: {calibration}")

    validation, scores = [], []
    for earlier, later in folds:
        model = _fit(kind, earlier, extra)
        scores.extend(model.decision_function(_matrix(later, extra)))
        validation.extend(later)
    raw = np.asarray(scores).reshape(-1, 1)
    if calibration == "platt":
        calibrator = LogisticRegression(C=1.0)
        calibrator.fit(raw, [o.label for o in validation], sample_weight=weights(validation))
    else:
        calibrator = IdentityCalibrator()
    metrics = threshold = None
    if not probability_only:
        uncalibrated = 1 / (1 + np.exp(-np.clip(raw[:, 0], -700, 700)))
        metrics = compute_metrics(validation, uncalibrated >= 0.5, uncalibrated)
        cal_probs = calibrator.predict_proba(raw)[:, 1]
        threshold = _threshold(validation, cal_probs)
    return CalibratedModel(_fit(kind, train, extra), calibrator, threshold), metrics
