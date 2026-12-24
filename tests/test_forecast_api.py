"""Проверка двух моделей на одних и тех же ценах, только по доступным тогда наблюдениям."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from avia import admin_panel, forecast, tp_recent
from avia.bot import Bot
from avia.config import Settings, load_settings
from avia.history import PriceHistory
from avia.models import Query
from avia.tp_research import ObservationArchive

TODAY = date(2026, 12, 24)
TRAIN_DAY = TODAY - timedelta(days=22)
VAL_DAY = TODAY - timedelta(days=8)


def utc(day):
    return datetime.combine(day, time(18)).astimezone(timezone.utc)


def synthetic(history, mode):
    # В каждом блоке есть падения и рост. Доходчивый сигнал для обычной
    # модели — число оставшихся дней. Более сильный сигнал — цена API.
    rows, data = [], []
    for day, size in [(TRAIN_DAY, 560), (VAL_DAY, 120)]:
        for i in range(size):
            destination = "Y" + chr(65 + i // 26) + chr(65 + i % 26)
            early = i % 8 < 4
            q = Query("MOW", destination, day + timedelta(days=3 if early else 4))
            drops = i % 4 < (3 if early else 1)
            if mode == "api_only":
                drops = i % 2 == 0
            for offset, price in [(0, 10000), (1, 9000 if drops else 11000)]:
                rows.append((q.origin, destination, q.depart.isoformat(), "", 1,
                             (day + timedelta(days=offset)).isoformat(), price, price, price, 1))
            amount = 8000 if drops else 12000
            if mode == "reverse" and day == VAL_DAY:
                amount = 20000 - amount
            received = utc(day) + timedelta(days=int(mode == "late"))
            data.append(tp_recent.Observation(q, amount, utc(day) - timedelta(hours=5), received))
    with history._connect() as db:
        db.executemany("INSERT INTO route_daily VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return data


@pytest.mark.parametrize("mode,active", [("signal", True), ("reverse", False), ("late", False)])
def test_end_to_end_admits_only_verified_signal(tmp_path, mode, active):
    pytest.importorskip("sklearn")
    hist = PriceHistory(tmp_path / "history.sqlite")
    directory = tmp_path / "forecast"
    items = synthetic(hist, mode)
    store = ObservationArchive(directory)
    store.record(items + items)
    report = forecast.train_and_eval(hist, directory, today=TODAY, use_tp=True)
    assert report == forecast.load_report(directory)
    assert report["unconfirmed"] == 680 and report["samples_total"] == 680
    assert report["train_last_depart"] < report["test_from"] == VAL_DAY.isoformat()
    assert report["lead_days"] == [3, 4]
    assert report["train_rows"] == 560 and report["test_rows"] == 120
    assert report["verdict"] == "лучше правил"
    api = report["api"]
    assert api["active"] is active
    if mode == "late":
        assert api["status"] == "накопление" and api["train_rows"] == api["test_rows"] == 0
    else:
        assert api["train_rows"] == 560 and api["test_rows"] == 120
        assert (api["metrics"]["with_api"]["accuracy"] > api["metrics"]["base"]["accuracy"]) is active

    with hist._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM route_daily").fetchone()[0] == 1360
    item = items[-1]
    stats = {"last_price": 10000, "median": 10000, "p25": 10000, "samples": 1}

    def predict(use_tp, moment, query=item.query):
        return forecast.predict_drop_prob(hist, query, stats, directory, moment.timestamp(), use_tp=use_tp)

    now = item.received_at
    base = predict(False, now)
    assert 0 < base < 1
    assert (predict(True, now) < base) is active
    for moment in (now - timedelta(seconds=1), item.found_at + timedelta(hours=48)):
        assert predict(True, moment) == predict(False, moment)
    other = replace(item.query, adults=2)
    assert predict(True, now, other) is None
    for days in (1, 90):
        assert predict(True, now, replace(item.query, depart=VAL_DAY + timedelta(days=days))) is None
    store.path.write_bytes(b"corrupt")
    assert predict(True, now) == base


def test_cutoff_excludes_unfinished_flights_and_singletons(tmp_path):
    hist = PriceHistory(tmp_path / "history.sqlite")
    synthetic(hist, "signal")
    with hist._connect() as db:
        for day in (TRAIN_DAY, VAL_DAY):
            db.execute("INSERT INTO route_daily VALUES ('LED','MOW',?,'',1,?,8000,8000,8000,1)",
                       ((TODAY - timedelta(days=1)).isoformat(), day.isoformat()))
    data = forecast.prepare_dataset(hist, today=TODAY)
    train, check = forecast._forward_split([o for o in data if o.subsequent_min is not None])
    assert len(train) == 560 and len(check) == 120
    assert all(o.origin != "LED" for o in train + check)
    assert max(o.depart for o in train) < min(o.obs_date for o in check)
    assert not {o.flight_key for o in train}.intersection(o.flight_key for o in check)


def test_archive_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("FORECAST_TP", "0")
    assert not load_settings().forecast_tp
    monkeypatch.setenv("FORECAST_TP", "1")
    assert load_settings().forecast_tp
    s = Settings(sites=[], storage_dir=tmp_path, forecast_tp=True, forecast_retrain_days=1)
    bot = SimpleNamespace(s=s, history=PriceHistory(tmp_path / "history.sqlite"))
    assert Bot._collect_forecast_data(bot)["forecast"]["archive"] == {"total": 0, "valid": 0}
    assert not s.forecast_dir.exists()
    store = ObservationArchive(s.forecast_dir)
    now = datetime.now(timezone.utc)
    q = Query("MOW", "KUF", date.today() + timedelta(days=10))
    item = tp_recent.Observation(q, 9000, now - timedelta(hours=4), now)
    store.record([item, item, replace(item, found_at=now-timedelta(days=5), received_at=now-timedelta(days=4))])
    ctx = Bot._collect_forecast_data(bot)
    assert ctx["forecast"]["archive"] == {"total": 2, "valid": 1}
    text = admin_panel.build_forecast(ctx)
    assert "пригодны сейчас 1" in text and "ежедневно" in text
    assert "9000" not in text and "KUF" not in text
    store.path.write_bytes(b"corrupt")
    assert "Архив Aviasales недоступен" in admin_panel.build_forecast(Bot._collect_forecast_data(bot))


def test_latest_real_check_decides_the_target():
    row = forecast.Observation("MOW", "AER", TODAY, None, 1, TRAIN_DAY, 8500, 10000, 10000, 2,
                               subsequent_min=9500, subsequent_last=10500)
    assert forecast._latest_price(row, {"last_price": 10000}).label == 1
    assert forecast._latest_price(row, {"last_price": 9999}).label == 0
    assert forecast._price_features(row, None)[-2:] == [-1.0, -1.0]
    assert forecast._price_features(row, {"min": 8500, "volatility_pct": 0.0})[-2:] == [1.0, 0.0]


def test_no_forecast_outside_approved_subset(tmp_path):
    pytest.importorskip("sklearn")
    hist = PriceHistory(tmp_path / "history.sqlite")
    directory = tmp_path / "forecast"
    items = synthetic(hist, "api_only")
    store = ObservationArchive(directory)
    store.record(items)
    rep = forecast.train_and_eval(hist, directory, today=TODAY, use_tp=True)
    assert rep["verdict"] == "не лучше правил" and rep["api"]["active"]
    stats = {"last_price": 10000, "median": 10000, "p25": 10000, "samples": 1}
    item = items[-1]
    args = hist, item.query, stats, directory, item.received_at.timestamp()
    assert forecast.predict_drop_prob(*args, use_tp=False) is None
    assert forecast.predict_drop_prob(*args, use_tp=True) < 0.1
    store.path.unlink()
    assert forecast.predict_drop_prob(*args, use_tp=True) is None
    assert not store.path.exists()
