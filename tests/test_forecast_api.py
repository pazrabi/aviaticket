"""Проверка двух моделей на одних и тех же ценах, только по доступным тогда наблюдениям."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from random import Random
from types import SimpleNamespace

import pytest

from avia import admin_panel, forecast, tp_recent
from avia.bot import Bot
from avia.config import Settings, load_settings
from avia.history import PriceHistory
from avia.models import Query
from avia.tp_research import ObservationArchive

TODAY = date(2026, 12, 24)
VAL_DAY = TODAY - timedelta(days=8)
TRAIN_DAYS = [VAL_DAY - timedelta(days=9 * i) for i in range(8, 0, -1)]
BLOCK_SIZE = 112
TRAIN_SIZE = len(TRAIN_DAYS) * BLOCK_SIZE
INSERT_SEARCH = """
    INSERT INTO forecast_searches
        (origin, destination, depart, return_date, adults, day, search_id, observed_at,
         currency, baggage, sites, price, second_price, offers)
    VALUES (?,?,?,'',1,?,?,?,'RUB','without',?,?,?,2)
"""


def utc(day):
    return datetime.combine(day, time(18)).astimezone(timezone.utc)


def search(q, moment, price, *, sites="a,b"):
    day = moment.astimezone().date()
    return (q.origin, q.destination, q.depart.isoformat(), day.isoformat(),
            f"{q.destination}-{moment.timestamp()}", moment.timestamp(), sites, price, price + 100)


def synthetic(history, mode):
    # Новые направления в каждом блоке. Город не даёт подсказки об исходе.
    # До вылета три дня — скидка в 75% случаев, четыре дня — в 25%.
    # В api_only сроки ничего не объясняют. В reverse сигнал меняется только в проверке.
    rows, data = [], []
    rng = Random(42)
    for block, day in enumerate([*TRAIN_DAYS, VAL_DAY]):
        cities = [chr(65 + block) + chr(65 + i // 26) + chr(65 + i % 26) for i in range(BLOCK_SIZE)]
        rng.shuffle(cities)
        for i, destination in enumerate(cities):
            early = i % 8 < 4
            q = Query("MOW", destination, day + timedelta(days=3 if early else 4))
            drops = i % 4 < (3 if early else 1)
            if mode == "api_only":
                drops = i % 2 == 0
            # Девять предыдущих поисков дают историю для показа. Состав продавцов
            # изменился, поэтому собственных подтверждённых исходов у них нет.
            previous = utc(day - timedelta(days=1))
            rows.extend(search(q, previous - timedelta(hours=h), 10000, sites="a")
                        for h in range(9))
            # Только для десятого поиска есть два полных дня наблюдений до вылета.
            rows.append(search(q, utc(day), 10000))
            for lead in (2, 1):
                rows.append(search(q, utc(q.depart - timedelta(days=lead)), 9000 if drops else 11000))
            amount = 8000 if drops else 12000
            if mode == "reverse" and day == VAL_DAY:
                amount = 20000 - amount
            # Даже опоздание на секунду нельзя исправить срезом на конец суток.
            received = utc(day) + timedelta(seconds=int(mode == "late"))
            data.append(tp_recent.Observation(q, amount, utc(day) - timedelta(hours=5), received))
    with history._connect() as db:
        db.executemany(INSERT_SEARCH, rows)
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
    assert report["unconfirmed"] == 11 * len(items) and report["samples_total"] == len(items)
    assert report["train_last_depart"] < report["test_from"] == VAL_DAY.isoformat()
    assert report["lead_days"] == [3, 4]
    assert report["train_rows"] == TRAIN_SIZE and report["test_rows"] == BLOCK_SIZE
    assert report["verdict"] == "лучше правил"
    api = report["api"]
    assert api["active"] is active
    if mode == "late":
        assert api["status"] == "накопление" and api["train_rows"] == api["test_rows"] == 0
    else:
        assert api["train_rows"] == TRAIN_SIZE and api["test_rows"] == BLOCK_SIZE
        assert (api["metrics"]["with_api"]["accuracy"] > api["metrics"]["base"]["accuracy"]) is active

    with hist._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM forecast_searches").fetchone()[0] == 12 * len(items)
    item = items[-1]
    stats = {"last_price": 10000, "median": 10000, "p25": 10000, "samples": 10}

    def predict(use_tp, moment, query=item.query):
        return forecast.predict_drop_prob(hist, query, stats, directory, moment.timestamp(), use_tp=use_tp)

    now = utc(VAL_DAY)
    base = predict(False, now)
    assert 0 < base < 1
    assert (predict(True, now) < base) is active
    assert predict(True, now - timedelta(seconds=1)) is None
    assert predict(True, item.found_at + timedelta(hours=48)) is None
    other = replace(item.query, adults=2)
    assert predict(True, now, other) is None
    for days in (1, 90):
        assert predict(True, now, replace(item.query, depart=VAL_DAY + timedelta(days=days))) is None
    store.path.unlink()
    ObservationArchive(directory)
    assert predict(True, now) == base
    store.path.write_bytes(b"corrupt")
    assert predict(True, now) == base


def test_cutoff_excludes_unfinished_flights_and_singletons(tmp_path):
    hist = PriceHistory(tmp_path / "history.sqlite")
    synthetic(hist, "signal")
    with hist._connect() as db:
        for day in (TRAIN_DAYS[0], VAL_DAY):
            q = Query("LED", "MOW", day + timedelta(days=3))
            db.execute(INSERT_SEARCH, search(q, utc(day), 8000))
        # По этому вылету есть несколько поисков, но нет покрытия конца окна.
        q = Query("LED", "AER", TODAY + timedelta(days=30))
        for i in range(3):
            db.execute(INSERT_SEARCH, search(q, utc(VAL_DAY + timedelta(days=i)), 8000))
    data = forecast.prepare_dataset(hist, today=TODAY)
    train, check = forecast._forward_split([o for o in data if o.subsequent_min is not None])
    assert len(train) == TRAIN_SIZE and len(check) == BLOCK_SIZE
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


@pytest.mark.parametrize("price,label", [(10000, 1), (9999, 0)])
def test_latest_real_check_decides_the_target(tmp_path, price, label):
    hist = PriceHistory(tmp_path / "history.sqlite")
    q = Query("MOW", "AER", VAL_DAY + timedelta(days=3))
    moment = utc(VAL_DAY)
    with hist._connect() as db:
        db.executemany(INSERT_SEARCH, [
            search(q, moment - timedelta(hours=4), 8500),
            search(q, moment, price),
            search(q, moment + timedelta(days=1), 9500),
            search(q, moment + timedelta(days=2), 10500),
        ])
    points = forecast.prepare_dataset(hist, today=TODAY)
    [latest] = [o for o in points if o.as_of == moment]
    assert latest.min_price == price
    assert latest.subsequent_min == 9500 and latest.subsequent_last == 10500
    assert latest.label == label


def test_no_forecast_outside_approved_subset(tmp_path):
    pytest.importorskip("sklearn")
    hist = PriceHistory(tmp_path / "history.sqlite")
    directory = tmp_path / "forecast"
    items = synthetic(hist, "api_only")
    store = ObservationArchive(directory)
    store.record(items)
    rep = forecast.train_and_eval(hist, directory, today=TODAY, use_tp=True)
    assert rep["verdict"] == "не лучше правил" and rep["api"]["active"]
    stats = {"last_price": 10000, "median": 10000, "p25": 10000, "samples": 10}
    item = items[-1]
    args = hist, item.query, stats, directory, item.received_at.timestamp()
    assert forecast.predict_drop_prob(*args, use_tp=False) is None
    assert forecast.predict_drop_prob(*args, use_tp=True) < 0.1
    store.path.unlink()
    assert forecast.predict_drop_prob(*args, use_tp=True) is None
    assert not store.path.exists()
