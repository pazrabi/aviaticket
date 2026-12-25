"""Доступность признаков на момент поиска и совпадение с прогнозом для клиента."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from statistics import mean, stdev

import pytest

from avia.forecast_features import FEATURE_NAMES, Observation, enrich, extract_features

TODAY = date(2026, 12, 21)
DEPART = TODAY + timedelta(days=10)


def point(offset, price, *, hour=12, **kwargs):
    day = TODAY + timedelta(days=offset)
    base = Observation(
        "MOW", "AER", DEPART, None, 1, day, price, price, price, 1,
        observed_at=datetime.combine(day, datetime.min.time()).replace(hour=hour).timestamp(),
        sites="a,b", baggage="without",
    )
    return replace(base, **kwargs)


def vector(obs):
    return dict(zip(FEATURE_NAMES, extract_features(obs), strict=True))


def test_measurement_prices_and_continuous_trends():
    rows = [point(-7, 10000), point(-4, 8000), point(-1, 12000), point(0, 9000, sites="b", second_price=9900, third_price=10800)]
    enrich(rows)
    last = rows[-1]
    result = vector(last)
    assert result["samples"] == 4
    assert result["trend_3d"] == 12.5 and result["trend_7d"] == -10
    assert result["trend_3d_known"] == 1 and vector(rows[0])["trend_3d_known"] == 0
    assert last.stats["trend_3d"] == "up" and last.stats["trend_7d"] == "down"
    assert result["price_rel_min"] == 9000 / 8000
    assert result["price_rel_max"] == 9000 / 12000
    assert result["days_since_min"] == 4
    assert result["percentile_of_last"] == 50
    assert result["volatility_pct"] == pytest.approx(100 * stdev([10, 8, 12, 9]) / mean([10, 8, 12, 9]))
    assert result["site_count"] == 1 and result["site_coverage"] == 0.5
    assert result["second_gap_pct"] == 10 and vector(rows[0])["second_gap_pct"] == -1
    assert result["third_gap_pct"] == 20 and vector(rows[0])["third_gap_pct"] == -1
    assert result["new_year_period"] == 1 and result["may_period"] == 0
    assert vector(replace(last, depart=date(2027, 5, 1)))["may_period"] == 1
    assert result["baggage_without"] == 1 and result["baggage_with"] == 0


def test_direction_per_passenger_uses_only_comparable_prior_days():
    rows = [
        point(-91, 50000), point(-90, 12000, adults=2),
        point(-4, 1500, baggage="with"), point(-3, 17000, destination="LED"),
        point(-2, 8000, depart=TODAY + timedelta(days=30)), point(-1, 26000, return_date=DEPART + timedelta(days=3)),
        point(0, 1000, hour=6, depart=DEPART + timedelta(days=1)),
        point(0, 14000),
    ]
    enrich(rows)
    result = vector(rows[-1])
    assert result["price_rel_direction"] == 2  # 14 000 / медиана (6000, 8000)
    assert result["samples"] == 1
    assert result["days_since_min"] == 0


def test_live_vector_matches_training_despite_later_checks_and_labels():
    rows = [
        point(-100, 300), point(-7, 10000), point(0, 9000, hour=9), point(0, 12000),
        point(0, 1000), point(0, 1500, hour=13), point(1, 8000),
    ]
    enrich(rows)
    check = rows[3]
    assert check.as_of.timestamp() == check.observed_at
    assert check.stats["samples"] == rows[4].stats["samples"] == 3
    assert check.stats["min"] == 9000
    live = [replace(o, stats=None, curve=None) for o in rows[1:4]]
    enrich(live, target=live[-1])
    assert live[0].stats is None
    assert live[-1].stats == check.stats
    assert vector(live[-1]) == vector(replace(check, label=1, subsequent_min=1000, purchase_price=1500))


def test_price_curve_uses_completed_days_only_and_respects_the_cutoff():
    rows = []
    for offset, price in [(-20, 12000), (-13, 8000)]:
        for i in range(30):
            rows.append(point(offset, price, destination=f"X{i:02}", depart=TODAY - timedelta(days=6)))
    current = point(0, 9000)
    # Следующие цены на этот же вылет меняют медиану, но станут известны позже.
    rows += [current, *[point(0, 5000, hour=16) for _ in range(50)]]
    enrich(rows)
    assert current.curve == {"8-14": {"ratio": 1.2, "samples": 30}, "0-7": {"ratio": 0.8, "samples": 30}}
    assert vector(current)["curve_ratio"] == 1.2
    assert vector(current)["curve_closer_rel"] == pytest.approx(0.8 / 1.2)
    assert rows[30].curve == {"8-14": {"ratio": 1, "samples": 30}}
    assert rows[0].curve == {}


def test_expiring_prices_sites_and_repeated_lows():
    rows = [point(-91, 5000, sites="a,b,c"), point(-90, 8000), point(-30, 8000), point(0, 10000)]
    enrich(rows)
    current = vector(rows[-1])
    assert current["samples"] == 3 and current["price_rel_min"] == 1.25
    assert current["days_since_min"] == 30
    assert current["site_coverage"] == 1
    assert current["volatility_pct"] == pytest.approx(100 * stdev([8, 8, 10]) / mean([8, 8, 10]))
    assert rows[-1].stats["p25"] == 8000
