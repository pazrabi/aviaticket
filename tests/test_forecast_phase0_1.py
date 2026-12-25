"""Тесты Фаз 0–1 мастер-плана прогноза: телеметрия, схема v2, пересечение сайтов и дедупликация."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from avia import advice, forecast
from avia.forecast_features import (
    Observation,
    _Series,
    _context,
    common_site_min,
    dedupe_daily,
)
from avia.forecast_training import (
    constant_strategy_flag,
    prior_baseline_brier,
    summarize_decisions,
)
from avia.history import PriceHistory
from avia.models import Offer, Query, SiteResult

TODAY = date(2026, 12, 25)
DEPART = date(2027, 1, 20)


def _obs(day: date, price: int, *, dest: str = "AER", hour: int = 12,
         sites: str = "a,b", site_mins: dict[str, int] | None = None,
         label: int = 0, purchase: int | None = None, adults: int = 1) -> Observation:
    return Observation(
        origin="MOW",
        destination=dest,
        depart=DEPART,
        return_date=None,
        adults=adults,
        obs_date=day,
        min_price=price,
        p25_price=price,
        median_price=price,
        samples=1,
        label=label,
        subsequent_min=price,
        subsequent_last=price,
        purchase_price=price if purchase is None else purchase,
        observed_at=datetime.combine(day, time(hour)).timestamp(),
        baggage="without",
        sites=sites,
        search_id=f"{dest}-{day}-{hour}",
        site_min_prices=site_mins,
    )


def test_constant_strategy_and_prior_brier_equal_flight_weights():
    assert constant_strategy_flag([1, 1, 1]) == "always_wait"
    assert constant_strategy_flag([0, 0]) == "always_buy"
    assert constant_strategy_flag([0, 1]) is None
    assert constant_strategy_flag([]) is None

    # 201 повтор одного вылета с label=1 и 1 обычный вылет с label=0 -> взвешенная доля 0.5.
    train = [_obs(date(2026, 12, 1), 10000, dest="AER", hour=i % 24, label=1) for i in range(201)]
    train.append(_obs(date(2026, 12, 2), 10000, dest="LED", label=0))
    test = [
        _obs(date(2026, 12, 10), 10000, dest="KZN", label=1),
        _obs(date(2026, 12, 10), 10000, dest="OVB", label=0),
    ]
    assert prior_baseline_brier(train, test) == 0.25


def test_summarize_decisions_reports_flight_skew_and_tail_risk():
    rows = [_obs(date(2026, 12, 10), 10000, dest="AER", hour=i % 24, label=1, purchase=9000) for i in range(201)]
    rows.append(_obs(date(2026, 12, 10), 10000, dest="LED", label=0, purchase=12000))
    decisions = [1] * len(rows)
    probs = [0.78] * len(rows)
    diag = summarize_decisions(rows, decisions, probs)

    assert diag["unique_flights"] == 2
    assert diag["constant_strategy"] == "always_wait"
    assert diag["top_flight_share"] == pytest.approx(201 / 202, abs=1e-4)
    # Равный вес: AER экономит +1000 ₽, LED переплачивает -2000 ₽ -> среднее -500 ₽.
    assert diag["mean_savings_rub"] == -500.0
    assert diag["spike_over_10_pct"] == 50.0
    assert diag["p95_overpayment_pct"] == 20.0
    assert diag["prob_mean"] == 0.78


def test_is_model_better_prefers_lower_risk_without_accuracy_contradiction():
    baseline = {"risk_pct": 12.0, "missed_opportunity_pct": 8.0, "accuracy": 0.70}
    better_risk = {"risk_pct": 9.5, "missed_opportunity_pct": 6.5, "accuracy": 0.65}
    tied_better_acc = {"risk_pct": 12.0, "missed_opportunity_pct": 8.0, "accuracy": 0.75}
    tied_same_acc = {"risk_pct": 12.0, "missed_opportunity_pct": 8.0, "accuracy": 0.70}
    worse = {"risk_pct": 12.5, "missed_opportunity_pct": 7.0, "accuracy": 0.80}

    assert forecast.is_model_better(better_risk, baseline) is True
    assert forecast.is_model_better(tied_better_acc, baseline) is True
    assert forecast.is_model_better(tied_same_acc, baseline) is False
    assert forecast.is_model_better(worse, baseline) is False


def test_forecast_searches_v2_persists_rich_fields_and_survives_prune(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    q = Query("MOW", "AER", DEPART)
    now = datetime(2026, 11, 1, 10).timestamp()
    after_prune = datetime(2026, 12, 20, 10).timestamp()

    history.annotate(q, [
        SiteResult("aviasales", True, [
            Offer("aviasales", 5200, offer_id="1", airline="DP", flight_numbers=["DP101"],
                  depart_at="2027-01-20T08:30", transfers=1, duration="5ч 10м"),
            Offer("aviasales", 6000, offer_id="2", airline="SU", flight_numbers=["SU1120"],
                  depart_at="2027-01-20T12:00", transfers=0, duration="3ч 20м"),
        ]),
        SiteResult("city", True, [
            Offer("city", 5000, offer_id="3", airline="DP", flight_numbers=["DP103"],
                  depart_at="2027-01-20T14:45", transfers=1, duration="4ч 50м"),
            Offer("city", 7000, offer_id="4", airline="S7", flight_numbers=["S7204"],
                  depart_at="2027-01-20T18:00", transfers=0, duration="3ч 15м"),
        ]),
    ], now=now, search_id="s1")

    [row] = history.get_forecast_searches()
    assert json.loads(row["site_min_prices"]) == {"aviasales": 5200, "city": 5000}
    assert row["cheapest_site"] == "city"
    assert row["cheapest_airline"] == "DP"
    assert row["cheapest_flight_no"] == "DP103"
    assert row["cheapest_depart_hour"] == 14
    assert row["cheapest_transfers"] == 1
    assert row["cheapest_duration_min"] == 290
    assert row["carrier_count"] == 3
    assert row["p50_offer_price"] == 5600
    assert row["direct_min_price"] == 6000

    history.prune(keep_days=45, now=after_prune)
    [after] = PriceHistory(history.path).get_forecast_searches()
    assert dict(after) == dict(row)


def test_forecast_searches_v2_migration_from_legacy_schema(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    with history._connect() as db:
        db.execute("DROP TABLE forecast_searches")
        db.execute(
            """CREATE TABLE forecast_searches (
                origin TEXT NOT NULL, destination TEXT NOT NULL, depart TEXT NOT NULL,
                return_date TEXT NOT NULL DEFAULT '', adults INTEGER NOT NULL,
                day TEXT NOT NULL, search_id TEXT NOT NULL, observed_at REAL NOT NULL,
                currency TEXT NOT NULL, baggage TEXT NOT NULL DEFAULT '',
                sites TEXT NOT NULL, price INTEGER NOT NULL, second_price INTEGER,
                offers INTEGER NOT NULL, third_price INTEGER,
                PRIMARY KEY (origin, destination, depart, return_date, adults, day, search_id, currency, baggage)
            )"""
        )
    upgraded = PriceHistory(history.path)
    with upgraded._connect() as db:
        cols = {c[1] for c in db.execute("PRAGMA table_info(forecast_searches)")}
    assert {"site_min_prices", "cheapest_airline", "cheapest_transfers",
            "direct_min_price", "p50_offer_price", "carrier_count"} <= cols


def test_common_site_intersection_recovers_labels_across_site_dropout(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    q = Query("MOW", "AER", date(2026, 12, 20))
    # День 1: сайты a, b, c (a=10000, b=10200, c=9000 — дешёвый c).
    # День 3: c отвалился, но a=9400, b=9500 (на общих сайтах a,b реальная скидка 6%!).
    # День 7: добавился сайт d=12000, a=9500, b=9600.
    snapshots = [
        (date(2026, 12, 1), [("a", 10000), ("b", 10200), ("c", 9000)]),
        (date(2026, 12, 3), [("a", 9400), ("b", 9500)]),
        (date(2026, 12, 7), [("a", 9500), ("b", 9600), ("d", 12000)]),
    ]
    for day, site_prices in snapshots:
        ts = datetime.combine(day, time(12)).timestamp()
        results = [SiteResult(s, True, [Offer(s, p, offer_id=f"{s}-{day}")]) for s, p in site_prices]
        history.annotate(q, results, now=ts, search_id=f"s-{day}")

    # Старое точное совпадение sites дало бы 0 меток; пересечение S0∩S1 восстанавливает метку!
    rows = forecast.prepare_dataset(history, today=TODAY, horizon_days=7)
    assert len(rows) == 1
    assert rows[0].obs_date == date(2026, 12, 1)
    assert rows[0].label == 1
    assert rows[0].subsequent_min == 9400
    assert rows[0].purchase_price == 9400

    # Проверка минимального пересечения 2 общих сайтов (при исходных >=2).
    o1 = _obs(date(2026, 12, 1), 9000, site_mins={"a": 10000, "b": 10200, "c": 9000})
    o2 = _obs(date(2026, 12, 3), 9400, site_mins={"a": 9400})
    assert common_site_min(o1, o2, min_common=2) is None


def test_context_and_dedupe_prevent_subscription_spam_pollution():
    day = date(2026, 12, 1)
    spam_series = _Series()
    for i in range(40):
        spam_series.add(_obs(day, 50000, dest="AER", hour=i % 24))
    normal_a = _Series()
    normal_a.add(_obs(day, 10000, dest="AER"))
    normal_a.add(_obs(day + timedelta(days=1), 10000, dest="AER"))

    assert len(dedupe_daily(spam_series.rows, mode="first")) == 1
    directions, _ = _context({
        ("spam",): spam_series,
        ("norm",): replace(normal_a),
    })
    # У spam 1 голос (50000), у norm 2 голоса (10000, 10000) -> медиана 10000, а не 50000!
    assert directions[("MOW", "AER", False, "without")] == 10000


def test_flat_price_percentile_uses_strict_greater_than():
    values = [5000] * 12
    percentile = 100 * sum(price > values[-1] for price in values) / len(values)
    assert percentile == 0.0
    rec = advice.build_advice({"samples": len(values), "percentile_of_last": percentile}, days_to_departure=25)
    assert rec is not None and rec.verdict == "wait"


def test_identity_calibrator_matches_raw_sigmoid_and_preserves_order():
    import numpy as np
    from avia.forecast_training import IdentityCalibrator

    cal = IdentityCalibrator()
    out = cal.predict_proba([[-2.0], [0.0], [2.0]])
    assert out.shape == (3, 2)
    assert out[1, 1] == pytest.approx(0.5)
    assert out[0, 1] < out[1, 1] < out[2, 1]
    assert np.allclose(out.sum(axis=1), 1.0)
