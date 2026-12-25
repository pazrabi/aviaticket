"""Оценки будущего минимума и подорожания для одного окна прогноза.

Минимум берётся по будущим замерам без цены сегодняшнего поиска.
Подорожание измеряется по последнему сопоставимому замеру окна.
Все цены включают всех пассажиров и оба плеча для билета туда-обратно.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import Any

from .forecast_features import Observation
from .forecast_training import (
    CalibratedModel,
    _matrix,
    fit_boosting,
    train_candidate,
    weights,
)

QUANTILES = {"min_p25_rub": 0.25, "min_p50_rub": 0.50}
MINIMUMS = (*QUANTILES, "min_mean_rub")
RISE_THRESHOLD_PCT = 5
MIN_CHECK_FLIGHTS = 10


def _rise(row: Observation) -> int:
    # Точное сравнение на границе +5% для целочисленных цен.
    return int(100 * row.subsequent_last >= (100 + RISE_THRESHOLD_PCT) * row.min_price)


def _targets(rows):
    import numpy as np

    # Считаем в процентах текущей цены, чтобы билет на семью не имел
    # большего веса, чем билет на одного пассажира.
    minimum = np.array([100 * o.subsequent_min / o.min_price for o in rows])
    return {
        **dict.fromkeys(MINIMUMS, minimum),
        "rise_prob": np.array([_rise(o) for o in rows]),
        "rise_pct": np.array([100 * max(o.subsequent_last - o.min_price, 0) / o.min_price for o in rows]),
    }


def _constant(key, y, w):
    """Оптимальная константа для той же функции потерь, вычисленная только на обучении."""
    import numpy as np

    if key in QUANTILES:
        order = np.argsort(y)
        i = np.searchsorted(np.cumsum(w[order]), QUANTILES[key] * w.sum())
        return float(y[order[i]])
    return float(np.average(y, weights=w))


def _fit_rise(train, folds):
    # Разбиения уже очищены от пересечений по времени и вылетам. Для роста
    # в ранних блоках может оказаться один класс, даже если скидки были.
    def relabel(rows):
        return [replace(o, label=_rise(o)) for o in rows]

    usable = [(relabel(a), relabel(b)) for a, b in folds if len({_rise(o) for o in a}) == 2]
    if len(usable) < 2 or len({o.label for _, b in usable for o in b}) < 2:
        return None
    model, _ = train_candidate("boosting", relabel(train), usable, probability_only=True)
    return model


def _score(key, y, predicted, constant, w):
    import numpy as np

    if key in QUANTILES:
        metric = "pinball_pct"
    elif key == "rise_prob":
        metric = "brier"
    else:
        metric = "rmse_pct"

    def loss(p):
        error = y - p
        if key in QUANTILES:
            alpha = QUANTILES[key]
            return float(np.average(np.maximum(alpha * error, (alpha - 1) * error), weights=w))
        mse = float(np.average(error ** 2, weights=w))
        return mse if key == "rise_prob" else mse ** 0.5

    return {
        "metric": metric,
        "model": round(loss(predicted), 6),
        "constant": round(loss(constant), 6),
        "unchanged": round(loss(100 if key in MINIMUMS else 0), 6),
    }


@dataclass
class OutcomeModel:
    regressors: dict[str, tuple[int, Any]] = field(default_factory=dict)
    rise: CalibratedModel | None = None
    constants: dict[str, float] = field(default_factory=dict)
    passed: tuple[str, ...] = ()

    def _predictions(self, rows):
        import numpy as np

        matrix = _matrix(rows, None)
        estimates = {key: sign * model.predict(matrix) for key, (sign, model) in self.regressors.items()}
        if self.rise is not None:
            estimates["rise_prob"] = self.rise.probabilities(rows)
        if "min_p25_rub" in estimates:
            # Независимые регрессии иногда пересекаются. Проверяем на тесте
            # уже упорядоченные квантили, как и при выдаче пользователю.
            low, high = (estimates[k] for k in QUANTILES)
            estimates["min_p25_rub"] = np.minimum(low, high)
            estimates["min_p50_rub"] = np.maximum(low, high)
        if "rise_pct" in estimates:
            # Переплата не может быть меньше вклада даже ровно порогового
            # роста. Последняя цена также не может быть ниже минимума окна.
            floor = np.maximum(RISE_THRESHOLD_PCT * estimates.get("rise_prob", 0),
                               estimates.get("min_mean_rub", 100) - 100)
            estimates["rise_pct"] = np.maximum(estimates["rise_pct"], floor)
        return estimates

    def evaluate(self, rows: list[Observation]) -> dict:
        """Отдельный допуск каждой величины на отложенных вылетах или их подмножестве."""
        import numpy as np

        flights = len({o.departure_key for o in rows})
        report = {"test_rows": len(rows), "test_flights": flights, "passed": [], "metrics": {}}
        if not rows:
            return report
        w = np.asarray(weights(rows))
        targets = _targets(rows)
        for key, predicted in self._predictions(rows).items():
            y = targets[key]
            result = _score(key, y, predicted, self.constants[key], w)
            report["metrics"][key] = result
            if flights < MIN_CHECK_FLIGHTS or np.ptp(y) == 0 or np.ptp(predicted) == 0:
                continue
            if key == "rise_prob" and result["model"] >= 0.25:
                continue
            if result["model"] < min(result["constant"], result["unchanged"]):
                report["passed"].append(key)
        return report

    def predict(self, obs: Observation, allowed: Iterable[str] | None = None) -> dict[str, int | float]:
        """Возвращает только величины с общим и, если указан, сегментным допуском.

        rise_prob — вероятность роста на 5% или больше от 0 до 1.
        rise_pct — ожидаемая переплата в процентах при ожидании до конца окна.
        При снижении или равенстве цены вклад в переплату равен нулю.
        """
        keys = set(self.passed)
        if allowed is not None:
            keys.intersection_update(allowed)
        if not keys:
            return {}
        result = {}
        for key, values in self._predictions([obs]).items():
            if key not in keys:
                continue
            value = float(values[0])
            if not isfinite(value):
                continue
            if key in MINIMUMS:
                value = round(obs.min_price * value / 100)
                if value < 1:
                    continue
            result[key] = value
        return result


def train_outcomes(train: list[Observation], test: list[Observation], folds) -> tuple[OutcomeModel, dict]:
    """Обучает оценки для размеченных поисков одного горизонта без подгонки по тесту."""
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingRegressor

    model = OutcomeModel()
    if not train:
        return model, model.evaluate(test)
    w = np.asarray(weights(train))
    for key, y in _targets(train).items():
        if np.ptp(y) == 0:
            continue
        model.constants[key] = _constant(key, y, w)
        if key == "rise_prob":
            model.rise = _fit_rise(train, folds)
            continue
        alpha, sign = QUANTILES.get(key), 1
        if alpha is not None and w[y == y.min()].sum() > alpha * w.sum():
            # На ступенчатых ценах начальная квантиль иногда равна минимуму.
            # Все остатки тогда неотрицательны и sklearn не разделяет их.
            # pinball(y, q) равен pinball(-y, 1-q) с обратным знаком прогноза.
            alpha, sign = 1 - alpha, -1
        estimator = HistGradientBoostingRegressor(
            loss="quantile" if alpha is not None else "squared_error", quantile=alpha,
            random_state=42, max_depth=3, max_leaf_nodes=8, min_samples_leaf=25,
            max_iter=80, learning_rate=0.05, l2_regularization=5.0, early_stopping=False,
        )
        model.regressors[key] = sign, fit_boosting(estimator, train, sign * y)
    summary = model.evaluate(test)
    model.passed = tuple(summary["passed"])
    return model, summary
