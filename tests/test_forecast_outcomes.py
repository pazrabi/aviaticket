"""Проверки прогнозов цены и роста внутри заданного окна наблюдений."""
from __future__ import annotations

import json
import pickle
from dataclasses import replace
from datetime import date, timedelta

import pytest

from avia.forecast_features import Observation
from avia.forecast_outcomes import MINIMUMS, _constant, _targets, train_outcomes
from avia.forecast_training import weights

pytest.importorskip("sklearn")


@pytest.fixture(scope="module", autouse=True)
def limit_threads():
    from threadpoolctl import threadpool_limits

    with threadpool_limits(limits=1):
        yield


def block(n):
    rows = []
    for i in range(60):
        day = date(2025, 1, 1) + timedelta(days=n * 90 + i)
        dep = day + timedelta(days=30)
        rises = i % 2 == 0
        low = 21000 if rises else 12000
        last = 24000 if rises else 15000
        rows.append(Observation(
            "MOW", "AER" if rises else "LED", dep, dep + timedelta(days=5),
            2, day, 20000, 20000, 20000, 1,
            label=int(not rises), subsequent_min=low, subsequent_last=last,
            window_end=day + timedelta(days=7),
        ))
    return rows


def test_price_targets_separate_future_discount_from_final_increase():
    obs = block(0)[0]
    samples = [replace(obs, subsequent_min=15000, subsequent_last=last)
               for last in (20999, 21000, 17000)]
    targets = _targets(samples)
    assert targets["rise_prob"].tolist() == [0, 1, 0]
    assert targets["rise_pct"].tolist() == pytest.approx([4.995, 5, 0])
    assert targets["min_mean_rub"].tolist() == [75, 75, 75]
    # Минимум следующей недели может быть и дороже текущей цены.
    assert _targets([obs])["min_p50_rub"][0] == 105


@pytest.fixture(scope="module")
def fitted():
    first, second, third, test = map(block, range(4))
    folds = [(first, second), (first + second, third)]
    train = first + second + third
    labels = [o.label for o in train]
    model, report = train_outcomes(train, test, folds)
    # Обучение вероятности роста не изменяет метки прогноза скидки.
    assert labels == [o.label for o in train]
    return pickle.loads(pickle.dumps(model)), json.loads(json.dumps(report, allow_nan=False))


def test_predictions_for_two_adults_and_round_trip_are_totals(fitted):
    model, report = fitted
    assert set(report["passed"]) == {*MINIMUMS, "rise_prob", "rise_pct"}
    for result in report["metrics"].values():
        assert result["model"] < min(result["constant"], result["unchanged"])
    high, low = [replace(o, label=None, subsequent_min=None, subsequent_last=None, purchase_price=None)
                 for o in block(4)[:2]]
    for obs, target in [(high, 21000), (low, 12000)]:
        prediction = model.predict(obs)
        assert prediction["min_p25_rub"] <= prediction["min_p50_rub"]
        for key in MINIMUMS:
            assert prediction[key] == pytest.approx(target, rel=0.05)
    assert model.predict(high)["rise_prob"] > 0.9
    assert model.predict(low)["rise_prob"] < 0.1
    assert model.predict(high)["rise_pct"] == pytest.approx(20, abs=1)
    assert 0 <= model.predict(low)["rise_pct"] < 1
    assert set(model.predict(high, allowed=["rise_prob"])) == {"rise_prob"}
    assert not model.predict(high, allowed=[])


def test_holdout_and_segment_gates(fitted):
    model, report = fitted
    test = block(4)
    assert model.evaluate([])["passed"] == []
    assert model.evaluate(test[:8] * 40)["passed"] == []
    same = test[:8] + [replace(o, adults=1, return_date=None) for o in test[:8]]
    assert model.evaluate(same)["test_flights"] == 8
    wrong = [replace(o, destination="AER" if o.destination == "LED" else "LED") for o in test]
    assert model.evaluate(wrong)["passed"] == []
    assert list(model.passed) == report["passed"]


def test_constant_forecast_gives_each_departure_equal_weight():
    import numpy as np

    expensive, cheap, another = block(0)[:3]
    samples = [expensive, another, *[cheap] * 30]
    y = _targets(samples)["min_p25_rub"]
    w = np.asarray(weights(samples))
    assert _constant("min_p25_rub", y, w) == 60
    assert _constant("min_p50_rub", y, w) == 105
    assert _constant("min_mean_rub", y, w) == pytest.approx(90)


def test_constant_targets_and_missing_calibration_are_not_zero_predictions():
    constant = block(0)[::2]
    model, report = train_outcomes(constant, block(2), [])
    assert not model.regressors and model.rise is None
    assert report["passed"] == [] and not model.predict(block(2)[0])
    # Переплата может меняться при одинаковой вероятности снижения цены.
    rows = [replace(o, subsequent_min=10000, label=1) for o in block(1)]
    model, _ = train_outcomes(rows, block(2), [(constant, rows)])
    assert model.rise is None
    assert model.regressors.keys() == {"rise_pct"}
