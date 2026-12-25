"""Границы горизонта, сопоставимость тарифа и цена решения о покупке."""
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone

import pytest

from avia import forecast, tp_recent
from avia.forecast_training import compute_metrics, weights
from avia.history import PriceHistory
from avia.models import Query
from avia.tp_research import ObservationArchive, read_feature_batch, read_features

DAY = date(2026, 12, 1)
DEPART = DAY + timedelta(days=180)


def search(offset, price, *, sites="a,b", baggage="without", currency="RUB"):
    day = DAY + timedelta(days=offset)
    return (day.isoformat(), datetime.combine(day, time(10)).timestamp(), sites, baggage, currency, price)


def dataset(tmp_path, searches, *, today=8):
    history = PriceHistory(tmp_path / "history.sqlite")
    with history._connect() as db:
        db.executemany("""
            INSERT INTO forecast_searches
            (origin,destination,depart,return_date,adults,day,search_id,observed_at,sites,baggage,currency,price,offers)
            VALUES ('MOW','LED',?,'',1,?,?,?,?,?,?,?,1)
        """, [(DEPART.isoformat(), day, day, *rest) for day, *rest in searches])
    return forecast.prepare_dataset(history, DAY + timedelta(days=today))


def test_half_year_before_departure_and_first_attainable_discount(tmp_path):
    rows = dataset(tmp_path, [search(0, 10000), search(2, 9500), search(4, 8100), search(7, 9000),
                              search(8, 4000)], today=10)
    first = rows[0]
    assert first.depart == DEPART and first.obs_date == DAY
    assert first.window_end == DAY + timedelta(days=7)
    assert first.label == 1 and first.subsequent_min == 8100 and first.purchase_price == 9500
    assert first.subsequent_last == 9000
    # В стратегии ожидания не удаётся купить по минимальной цене задним числом.
    pytest.importorskip("sklearn")
    assert compute_metrics([first], [1])["missed_opportunity_pct"] == 14
    assert compute_metrics([first], [0])["missed_opportunity_pct"] == 19


@pytest.mark.parametrize("days,today", [
    ([], 190), ([7], 190), ([1, 2], 190), ([1, 6, 7], 190), ([2, 4, 6, 7], 7),
])
def test_unobserved_days_do_not_become_negative_or_positive_examples(tmp_path, days, today):
    assert not dataset(tmp_path, [search(0, 10000), *(search(d, 8000) for d in days)], today=today)


def test_other_sites_currency_and_baggage_do_not_create_discounts(tmp_path):
    [row] = dataset(tmp_path, [
        search(0, 10000), search(1, 100, currency="USD"), search(2, 7000, baggage="with"),
        search(3, 6000, sites="a,b,c"), search(4, 9700), search(5, 8000, sites="a"), search(7, 14000),
    ])
    assert row.label == 0 and row.subsequent_min == 9700 and row.purchase_price == 14000
    pytest.importorskip("sklearn")
    wait = compute_metrics([row], [1])
    assert wait["overpayment_pct"] == 40
    assert wait["missed_opportunity_pct"] == 43 and wait["risk_pct"] == 83


def test_flights_have_equal_weight_and_do_not_cross_validation_boundary(tmp_path):
    [row] = dataset(tmp_path, [search(0, 10000), search(3, 9400), search(7, 8500)])
    other = replace(row, destination="KUF")
    w = weights([row] * 60 + [other] * 5)
    assert sum(w[:60]) == pytest.approx(sum(w[60:]))
    later = [replace(o, obs_date=DAY + timedelta(days=9), window_end=DAY + timedelta(days=16)) for o in (row, other)]
    incomplete = replace(row, destination="OVB", window_end=later[0].obs_date)
    before, after = forecast._partition([row, other, incomplete, *later], later)
    assert len(before) == len(after) == 1
    assert before[0].flight_key != after[0].flight_key
    assert before[0].depart > after[0].obs_date > before[0].window_end


def test_batch_api_has_same_past_only_view_and_expiry_as_online(tmp_path):
    q = Query("MOW", "LED", DEPART)
    now = datetime.combine(DAY, time(12), tzinfo=timezone.utc)
    past = now - timedelta(hours=5)
    later = now + timedelta(hours=2)
    archive = ObservationArchive(tmp_path)
    archive.record([
        tp_recent.Observation(q, 9000, past, now),
        tp_recent.Observation(q, 8000, past, now),
        tp_recent.Observation(q, 6000, past, later),
        tp_recent.Observation(q, 5000, past - timedelta(hours=3), now, expires_at=later),
    ])
    with archive.reader(tmp_path) as db:
        cases = [(q, t) for t in (past, now, later, past + timedelta(hours=48))]
        expected = [read_features(db, q, t) for _, t in cases]
        assert read_feature_batch(db, cases) == expected
        assert expected[0] is None and expected[-1] is None
        assert expected[1]["tp_last_rub"] == 8000 and expected[1]["tp_min_rub"] == 5000
        # Цена 5000 уже истекла, а о 6000 узнали позже последнего реального замера.
        assert read_features(db, q, now, valid_at=later.timestamp())["tp_min_rub"] == 8000
