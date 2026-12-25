"""Длинные окна, изоляция состава поездки и сквозной прогноз по нескольким срокам."""
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from unittest.mock import Mock

import pytest

from avia import admin_panel, forecast, tp_recent
from avia.forecast_training import _stopping_split, weights
from avia.history import PriceHistory
from avia.models import Query

DAY = date(2026, 12, 1)
Q = Query("MOW", "AER", DAY + timedelta(days=66), adults=2, return_date=DAY + timedelta(days=73))

INSERT = """
    INSERT INTO forecast_searches
      (origin, destination, depart, return_date, adults, day, search_id, observed_at,
       currency, baggage, sites, price, offers)
    VALUES (?,?,?,?,?,?,?,?,'RUB',?,?,?,1)
"""


def search(q, day, price, hour=12, *, fare="without", sites="a"):
    return (q.origin, q.destination, q.depart.isoformat(), q.return_date.isoformat() if q.return_date else "",
            q.adults, day.isoformat(), f"{day}-{hour}", datetime.combine(day, time(hour)).timestamp(),
            fare, sites, price)


def series(history):
    amounts = {0: 20_000, 10: 18_000, 25: 16_000, 47: 15_000, 63: 14_000, 65: 23_000}
    with history._connect() as db:
        db.executemany(INSERT, [search(Q, DAY + timedelta(days=i), amounts.get(i, 21_000)) for i in range(66)])
        for q in (replace(Q, adults=1), replace(Q, adults=3), replace(Q, return_date=None)):
            db.executemany(INSERT, [search(q, DAY + timedelta(days=i), 1) for i in range(1, 66)])


def test_same_search_has_five_independent_targets_and_one_feature_vector(tmp_path, monkeypatch):
    hist = PriceHistory(tmp_path / "h.sqlite")
    series(hist)
    reader = Mock(wraps=hist.get_forecast_searches)
    monkeypatch.setattr(hist, "get_forecast_searches", reader)
    data = forecast._SearchHistory(hist, Q.depart)
    results = [data.labelled(h)[0] for h in forecast.HORIZONS]
    reader.assert_called_once()
    assert [o.label for o in results] == [0, 1, 1, 1, 1]
    assert [o.subsequent_min for o in results] == [21000, 18000, 16000, 15000, 14000]
    assert [o.purchase_price for o in results] == [21000, 18000, 18000, 18000, 18000]
    assert results[-1].subsequent_last == 23000
    assert all(o.query == Q and o.obs_date == DAY for o in results)
    assert len({tuple(forecast.extract_features(o)) for o in results}) == 1
    assert not any(o.label is not None for o in data.candidates)
    assert forecast.supported(Q) and not tp_recent.supported(Q)
    with pytest.raises(ValueError):
        data.labelled(90)


def test_unfinished_or_interrupted_horizons_never_get_a_label(tmp_path):
    hist = PriceHistory(tmp_path / "h.sqlite")
    series(hist)
    for horizon in forecast.HORIZONS:
        end = Q.depart - timedelta(days=1) if horizon is None else DAY + timedelta(days=horizon)
        assert not forecast.prepare_dataset(hist, end, horizon_days=horizon)
    with hist._connect() as db:
        db.execute("DELETE FROM forecast_searches WHERE day BETWEEN '2026-12-17' AND '2026-12-22'")
    assert forecast.prepare_dataset(hist, Q.depart, horizon_days=14)[0].obs_date == DAY
    for horizon in (30, 60, None):
        assert all(o.obs_date != DAY for o in forecast.prepare_dataset(hist, Q.depart, horizon_days=horizon))
    assert forecast._duration(14, 14) is None
    assert forecast._duration(15, 14) == 14
    assert forecast._duration(180, None) == 179


def test_identical_outbound_flights_stay_together_in_every_split(tmp_path):
    hist = PriceHistory(tmp_path / "h.sqlite")
    series(hist)
    rows = forecast.prepare_dataset(hist, Q.depart)
    one = rows[0]
    other = replace(one, destination="LED")
    more = replace(one, adults=3, return_date=None)
    assert weights([one, more, other]) == [0.75, 0.75, 1.5]
    check = replace(more, obs_date=DAY + timedelta(days=12), window_end=DAY + timedelta(days=19))
    train, _ = forecast._partition([one, other], [check])
    assert train == [other]
    # У всех составов поездки один вылет, ни один из них не должен попасть в обучение.
    assert _stopping_split(rows)[0] == []
    rows.append(other)
    before, after = _stopping_split(rows)
    assert before == [len(rows) - 1] and after
    assert max(rows[i].window_end for i in before) < min(rows[i].obs_date for i in after)
    assert {rows[i].departure_key for i in before}.isdisjoint(rows[i].departure_key for i in after)


def test_nested_windows_cannot_report_conflicting_estimates():
    short = forecast.PriceForecast(7, 0.6, {"min_mean_rub": 10000, "rise_prob": 0.6})
    longer = forecast.PriceForecast(14, 0.4, {"min_mean_rub": 11000, "rise_prob": 0.4})
    longest = forecast.PriceForecast(30, 0.7, {"min_mean_rub": 9500})
    assert forecast._consistent([longer, short, longest, longest], 12500) == [
        short, forecast.PriceForecast(14, None, {"rise_prob": 0.4}), longest,
    ]


def test_eve_and_fixed_window_can_contribute_different_verified_predictions():
    week = forecast.PriceForecast(7, None, {"min_p50_rub": 9200})
    eve = forecast.PriceForecast(7, 0.6, {"min_p50_rub": 8900, "rise_prob": 0.2})
    assert forecast._consistent([week, eve], 10000) == [
        forecast.PriceForecast(7, 0.6, {"min_p50_rub": 9200, "rise_prob": 0.2}),
    ]
    conflict = forecast.PriceForecast(14, 0.7, {"min_p25_rub": 9700})
    assert forecast._consistent([conflict], 10000) == [forecast.PriceForecast(14, 0.7, {})]


def _training_rows():
    # Каждый блок заканчивается до начала следующего. В новом блоке новые вылеты.
    # Цена у первого направления всегда снижается, у второго всегда растёт.
    for block in range(9):
        for i in range(12):
            start = DAY - timedelta(days=95 * (9 - block) + i // 2)
            dep = start + timedelta(days=66)
            q = replace(Q, destination="AER" if i % 2 == 0 else "LED", depart=dep,
                        return_date=dep + timedelta(days=7))
            for hour in range(20):
                yield search(q, start, 20_000, hour)
            for offset in sorted({*range(3, 66, 3), 7, 14, 65}):
                day = start + timedelta(days=offset)
                yield search(q, day, 16000 if i % 2 == 0 else 24000)
                # У более дешёвого класса на эти даты нет сопоставимых будущих
                # замеров. Он не меняет ни исходный тариф, ни стоимость покупки.
                yield search(q, day, 15000, fare="with", sites=f"other{offset}")


def test_full_forecast_for_two_adults_and_only_validated_trip_types(tmp_path, monkeypatch):
    pytest.importorskip("sklearn")
    hist = PriceHistory(tmp_path / "h.sqlite")
    directory = tmp_path / "forecast"
    with hist._connect() as db:
        db.executemany(INSERT, _training_rows())
        for q in (Q, replace(Q, adults=1), replace(Q, return_date=None)):
            db.executemany(INSERT, [search(q, DAY, 20000, hour) for hour in range(10)])
    monkeypatch.setattr(forecast, "read_features", Mock(side_effect=AssertionError("API для группы")))
    report = forecast.train_and_eval(hist, directory, DAY, use_tp=True)
    assert report == forecast.load_report(directory)
    assert set(report["horizons"]) == {"7", "14", "30", "60", "departure"}
    for entry in report["horizons"].values():
        assert entry["verdict"] == "лучше правил"
        assert entry["metrics"]["model"]["pr_auc"] > 0.9
        assert entry["train_last_outcome"] < entry["test_from"]
        assert entry["eligible"]["segments"]["2-round"]["passed"]
        assert entry["outcomes"]["active"]
        assert 1 <= entry["boosting_iterations"] <= 80
    text = admin_panel.build_forecast(report)
    assert "До вылета" in text and "60 дн." in text and "риск роста" in text
    reader = Mock(wraps=hist.get_forecast_searches)
    monkeypatch.setattr(hist, "get_forecast_searches", reader)
    now = datetime.combine(DAY, time(9)).timestamp()
    points = forecast.predict_prices(hist, Q, forecast_dir=directory, now=now, use_tp=True)
    reader.assert_called_once()
    assert [point.days for point in points] == [7, 14, 30, 60, 65]
    assert points[0].drop_prob > 0.9
    assert points[0].outcomes["min_mean_rub"] == pytest.approx(16000, rel=0.05)
    assert points[0].outcomes["rise_prob"] < 0.1
    forecast.read_features.assert_not_called()
    for q in (replace(Q, adults=1), replace(Q, return_date=None)):
        assert not forecast.predict_prices(hist, q, forecast_dir=directory, now=now)
    # Девяти замеров для показа недостаточно даже при прямом вызове.
    assert not forecast.predict_prices(hist, Q, forecast_dir=directory, now=now - 3600)
    # Подмена горизонта не допускается, даже если идентификатор обучения совпадает.
    wrong = directory / "14" / "model.pkl"
    wrong.write_bytes((directory / "60" / "model.pkl").read_bytes())
    assert forecast.predict_drop_prob(hist, Q, forecast_dir=directory, now=now, horizon_days=14) is None
    assert forecast.predict_drop_prob(hist, Q, forecast_dir=directory, now=now, horizon_days=60) > 0.9
