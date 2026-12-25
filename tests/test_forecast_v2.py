"""Тесты ядра прогноза v2 (Фаза 2 мастер-плана)."""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta

import pytest

from avia.forecast_v2 import (
    FEATURE_NAMES_V2,
    MONOTONIC_DROP_CONSTRAINTS_V2,
    EmpiricalBayesRouteEncoder,
    PriorShiftCalibrator,
    RegretDecisionPolicy,
    choose_boosting_iterations,
    cluster_bootstrap_ci,
    effective_sample_size,
    extract_features_v2,
    fit_regret_abstain_band,
    flight_weights,
    prepare_daily_panel,
    regret_delta,
    selective_pareto,
    split_train_cal_thresh,
    weighted_brier,
)
from avia.forecast_features import Observation


def _obs(day: date, price: int, *, dest: str = "AER", hour: int = 12,
         depart: date | None = None, label: int = 0, sub_min: int | None = None,
         purchase: int | None = None, window_days: int = 7, **kwargs) -> Observation:
    dep = depart or (day + timedelta(days=20))
    return Observation(
        origin="MOW",
        destination=dest,
        depart=dep,
        return_date=None,
        adults=1,
        obs_date=day,
        min_price=price,
        p25_price=price,
        median_price=price,
        samples=1,
        label=label,
        subsequent_min=price if sub_min is None else sub_min,
        subsequent_last=price,
        purchase_price=price if purchase is None else purchase,
        observed_at=datetime.combine(day, time(hour)).timestamp(),
        window_end=day + timedelta(days=window_days),
        baggage="without",
        sites="a,b",
        search_id=f"{dest}-{day}-{hour}",
        **kwargs,
    )


def test_flight_weights_sum_to_unique_flights_not_rows():
    day = date(2026, 12, 1)
    rows = [_obs(day, 10000, dest="AER", depart=date(2027, 1, 10), hour=h) for h in range(20)]
    rows += [_obs(day, 10000, dest="LED", depart=date(2027, 1, 11))]
    w = flight_weights(rows)
    assert sum(w) == pytest.approx(2.0)
    assert sum(w[:20]) == pytest.approx(1.0)
    assert w[-1] == pytest.approx(1.0)
    assert effective_sample_size(w) == pytest.approx(4.0 / 1.05)


def test_extract_features_v2_uses_native_nan_and_eb_priors():
    assert len(FEATURE_NAMES_V2) == len(MONOTONIC_DROP_CONSTRAINTS_V2)
    train = [
        _obs(date(2026, 12, 1), 10000, dest="AER", label=1),
        _obs(date(2026, 12, 2), 10000, dest="AER", label=1),
        _obs(date(2026, 12, 3), 10000, dest="LED", label=0),
    ]
    enc = EmpiricalBayesRouteEncoder(smoothing=2.0).fit(train, [o.label for o in train])
    assert enc.transform_one(train[0]) > enc.transform_one(train[2])

    obs = _obs(
        date(2026, 12, 10), 10000, dest="KZN",
        cheapest_transfers=0, second_price=11000, carrier_count=3,
        cheapest_airline="DP", site_min_prices={"a": 10000, "b": 11500, "c": 12500},
    )
    vec = dict(zip(FEATURE_NAMES_V2, extract_features_v2(obs, route_encoder=enc), strict=True))
    assert math.isnan(vec["trend_3d"])
    assert math.isnan(vec["trend_7d"])
    assert math.isnan(vec["curve_ratio"])
    assert math.isnan(vec["direct_gap_pct"])
    assert vec["second_gap_pct"] == pytest.approx(10.0)
    assert vec["cheapest_is_direct"] == 1.0
    assert vec["carrier_count"] == 3.0
    assert vec["cross_site_outlier_pct"] == pytest.approx(20.0)
    assert vec["is_lcc"] == 1.0
    assert 0.0 < vec["route_eb_prior"] < 1.0


def test_choose_boosting_iterations_prevents_five_tree_collapse():
    assert choose_boosting_iterations([80, 80, 13]) == 80
    assert choose_boosting_iterations([5, 5, 5], min_iter=15) == 15
    assert choose_boosting_iterations([200, 180], max_iter=120) == 120
    assert choose_boosting_iterations([], default_iter=35) == 35


def test_prior_shift_calibrator_reduces_brier_under_base_rate_drop():
    probs = [0.76] * 20
    labels = [1] * 10 + [0] * 10
    w = [1.0] * 20
    raw_brier = weighted_brier(probs, labels, w)
    cal = PriorShiftCalibrator(shrinkage=1.0).fit(probs, labels, w)
    adj = cal.transform(probs)
    adj_brier = weighted_brier(adj, labels, w)
    assert adj[0] == pytest.approx(0.5, abs=0.02)
    assert adj_brier < raw_brier


def test_split_train_cal_thresh_is_disjoint_in_time_and_flights():
    base = date(2026, 10, 1)
    rows = [
        _obs(base + timedelta(days=i), 10000, dest=f"D{i:02d}", depart=base + timedelta(days=i + 30))
        for i in range(40)
    ]
    tr, cal, th = split_train_cal_thresh(rows, cal_frac=0.25, thresh_frac=0.25)
    assert tr and cal and th
    assert {o.departure_key for o in tr}.isdisjoint(o.departure_key for o in cal)
    assert {o.departure_key for o in cal}.isdisjoint(o.departure_key for o in th)
    assert {o.departure_key for o in tr}.isdisjoint(o.departure_key for o in th)
    assert max(o.window_end for o in tr) < min(o.obs_date for o in cal)
    assert max(o.window_end for o in cal) < min(o.obs_date for o in th)


def test_regret_policy_abstain_band_and_selective_pareto():
    day = date(2026, 12, 10)
    rows = [
        _obs(day, 10000, dest="AER", depart=day + timedelta(days=20), label=1, sub_min=8500, purchase=8500),
        _obs(day, 10000, dest="LED", depart=day + timedelta(days=21), label=0, sub_min=10000, purchase=11500),
        _obs(day, 10000, dest="KZN", depart=day + timedelta(days=22), label=0, sub_min=9900, purchase=10000),
        _obs(day, 10000, dest="OVB", depart=day + timedelta(days=23), label=1, sub_min=9000, purchase=9200),
    ]
    # Ожидание выгодно для AER (< 0), невыгодно для LED (> 0).
    assert regret_delta(rows[0]) < 0
    assert regret_delta(rows[1]) > 0

    preds = [-8.0, +10.0, +0.2, -0.3]
    policy = fit_regret_abstain_band(rows, preds, min_coverage=0.5)
    assert isinstance(policy, RegretDecisionPolicy)
    assert policy.decide(-8.0) == "wait"
    assert policy.decide(+10.0) == "buy"

    pareto = selective_pareto(rows, preds, coverages=(0.5, 1.0), n_resamples=200)
    assert pareto[0]["actual_coverage"] == 0.5
    assert pareto[0]["accuracy"] == 1.0
    assert pareto[0]["buy_precision"] == 1.0
    assert pareto[0]["wait_precision"] == 1.0

    pt, lo, hi = cluster_bootstrap_ci(rows, [1.0, 1.0, 0.0, 1.0], n_resamples=200)
    assert lo <= pt <= hi


def test_prepare_daily_panel_deduplicates_subscription_repeats():
    day = date(2026, 12, 1)
    rows = [_obs(day, 10000 + h * 100, dest="AER", depart=date(2027, 1, 10), hour=h) for h in range(10)]
    panel = prepare_daily_panel(rows, mode="first")
    assert len(panel) == 1
    assert panel[0].min_price == 10000
