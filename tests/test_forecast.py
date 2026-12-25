"""Тесты модуля прогнозирования цен (src/avia/forecast.py)."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, time, timedelta
from unittest.mock import Mock

import pytest

from avia import cli, forecast
from avia.advice import Advice, format_advice
from avia.history import PriceHistory
from avia.models import Offer, Query, SiteResult

TODAY = date(2026, 11, 4)
BLOCKS = 9
FLIGHTS_PER_BLOCK = 10


def _insert_searches(history, searches, *, sites="test_site", hours=(12,)):
    with history._connect() as db:
        db.executemany(
            """INSERT INTO forecast_searches
                 (origin, destination, depart, return_date, adults, day, search_id, observed_at,
                  currency, baggage, sites, price, second_price, offers)
               VALUES ('MOW', ?, ?, '', 1, ?, ?, ?, 'RUB', '', ?, ?, NULL, 1)""",
            [(dest, depart.isoformat(), day.isoformat(), f"{dest}-{depart}-{day}-{hour}",
              datetime.combine(day, time(hour)).timestamp(), sites, price)
             for dest, depart, day, price in searches for hour in hours],
        )


def _populate(history, *, constant=False):
    """В каждой партии два направления по пять дат вылета, по 10 известных исходов на вылет."""
    previous, searches = [], []
    for block in range(BLOCKS):
        start = TODAY - timedelta(days=20 * (BLOCKS - block))
        for dest in ("LED", "AER"):
            for offset in range(5):
                depart = start + timedelta(days=offset)
                previous.append((dest, depart, depart - timedelta(days=13), 10000))
                for lead in range(12, 0, -1):
                    # Скидка за пять дней до вылета видна из всех окон с 6 по 12 день.
                    price = 10000 if constant or lead > 5 else 5000
                    searches.append((dest, depart, depart - timedelta(days=lead), price))
    # Первая проверяемая точка — десятый поиск. Для другого продавца нет будущего покрытия.
    _insert_searches(history, previous, sites="earlier_site", hours=range(9, 18))
    _insert_searches(history, searches)


def _predict_current(history, directory, *, shadow=False, days=8):
    q = Query("MOW", "LED", TODAY + timedelta(days=days))
    now = datetime.combine(TODAY, time(12)).timestamp()
    for hour in range(9, 18):
        ts = datetime.combine(TODAY - timedelta(days=1), time(hour)).timestamp()
        previous = Offer("earlier_site", 10000, offer_id=f"previous-{hour}")
        history.annotate(q, [SiteResult(previous.site, True, [previous])], now=ts, search_id=f"s-{hour}")
    offer = Offer("test_site", 10000, offer_id="current")
    history.annotate(q, [SiteResult(offer.site, True, [offer])], now=now)
    return forecast.predict_drop_prob(
        history, q, history.route_stats(q, now=now), forecast_dir=directory, now=now, shadow=shadow,
    )


def _insert_price_raw(
    history: PriceHistory,
    origin: str,
    destination: str,
    depart: str,
    return_date: str | None,
    adults: int,
    price: int,
    obs_ts: float,
    search_id: str = "s1",
) -> None:
    with history._connect() as db:
        db.execute(
            "INSERT INTO price_history "
            "(offer_id, site, origin, destination, depart, return_date, adults, price, currency, observed_at, days_to_departure, search_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"off_{obs_ts}", "test_site", origin, destination, depart, return_date, adults, price, "RUB", obs_ts, 10, search_id),
        )


class TestForecastDatasetAndLabels:
    def test_calculate_labels_for_observed_price_changes(self, tmp_path):
        hist = PriceHistory(tmp_path / "history.sqlite")
        depart = date(2026, 10, 10)
        _insert_searches(hist, [
            ("LED", depart, date(2026, 10, 1), 10000),
            ("LED", depart, date(2026, 10, 3), 9000),
            ("LED", depart, date(2026, 10, 7), 12000),
            ("LED", depart, date(2026, 10, 9), 12000),
            ("AER", depart, date(2026, 10, 1), 10000),
            ("AER", depart, date(2026, 10, 5), 9700),
            ("AER", depart, date(2026, 10, 8), 9900),
        ])
        rows = forecast.prepare_dataset(hist, today=TODAY)
        assert {(r.destination, r.obs_date.day): (r.label, r.subsequent_min) for r in rows} == {
            ("LED", 1): (1, 9000), ("LED", 3): (0, 12000), ("AER", 1): (0, 9700),
        }

    def test_prepare_dataset_rebuilds_unrolled_price_history_when_route_daily_not_empty(self, tmp_path):
        """Старые сводки без валюты и тарифа не заменяют реальные поиски."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        with hist._connect() as db:
            db.executemany(
                """INSERT INTO route_daily VALUES
                   ('MOW', 'AER', '2026-10-10', '', 1, ?, 5000, 5000, 5000, 1)""",
                [("2026-10-01",), ("2026-10-04",), ("2026-10-08",)],
            )
        for day, price in [(1, 7000), (4, 6000), (8, 6500)]:
            ts = datetime(2026, 10, day, 10).timestamp()
            _insert_price_raw(hist, "MOW", "LED", "2026-10-10", None, 1, price, ts, f"s{day}")

        [row] = forecast.prepare_dataset(hist, today=TODAY)
        assert row.destination == "LED" and row.min_price == 7000 and row.label == 1
        assert len(hist.get_forecast_searches()) == 3

    def test_no_future_leakage_in_features(self, tmp_path):
        """Будущий замер меняет ответ, но не признаки уже сделанного прогноза."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        depart = date(2026, 10, 10)
        _insert_searches(hist, [
            ("LED", depart, date(2026, 10, 1), 5000),
            ("LED", depart, date(2026, 10, 4), 5500),
            ("LED", depart, date(2026, 10, 8), 6000),
        ])
        before = forecast.prepare_dataset(hist, today=TODAY)[0]
        _insert_searches(hist, [("LED", depart, date(2026, 10, 5), 1000)])
        after = forecast.prepare_dataset(hist, today=TODAY)[0]
        assert before.label == 0 and after.label == 1
        assert before.observed_at == after.observed_at
        assert forecast.extract_features(before) == forecast.extract_features(after)

    def test_extract_features_uses_stats_consistently(self):
        """Проверка согласованности признаков: extract_features использует stats для spread и samples."""
        obs = forecast.Observation(
            origin="MOW",
            destination="LED",
            depart=date(2026, 11, 20),
            return_date=None,
            adults=1,
            obs_date=date(2026, 11, 10),
            min_price=5000,
            p25_price=4500.0,
            median_price=5000.0,
            samples=2,  # внутридневное число
        )
        stats = {
            "median": 10000.0,
            "p25": 8000.0,
            "samples": 45,  # накопленная история
            "trend_3d": "up",
            "trend_7d": "down",
        }
        feat = forecast.extract_features(obs, precomputed_stats=stats)
        features = dict(zip(forecast.FEATURE_NAMES, feat, strict=True))
        assert features["price_rel_median"] == 0.5
        assert features["trend_3d"] == 1.0
        assert features["trend_7d"] == -1.0
        assert features["spread_p25_median"] == 0.8
        assert features["samples"] == 45.0


class TestForecastSplit:
    def test_split_no_flight_leakage_and_temporal_order(self, tmp_path):
        hist = PriceHistory(tmp_path / "history.sqlite")
        _populate(hist)
        rows = forecast.prepare_dataset(hist, today=TODAY)
        assert len(rows) == BLOCKS * FLIGHTS_PER_BLOCK * 10

        def check_split(earlier, later):
            flights = {o.flight_key for o in earlier}
            assert flights.isdisjoint(o.flight_key for o in later)
            assert max(o.window_end for o in earlier) < min(o.obs_date for o in later)
            assert {o.label for o in earlier} == {o.label for o in later} == {0, 1}

        train, holdout = forecast._forward_split(rows)
        check_split(train, holdout)
        assert len({o.flight_key for o in train}) == (BLOCKS - 1) * FLIGHTS_PER_BLOCK
        assert len({o.flight_key for o in holdout}) == FLIGHTS_PER_BLOCK

        folds = forecast._folds(train)
        assert len(folds) >= 2
        previous_end = date.min
        for earlier, later in folds:
            check_split(earlier, later)
            assert max(o.window_end for o in earlier) > previous_end
            previous_end = max(o.window_end for o in earlier)
            assert max(o.window_end for o in later) < min(o.obs_date for o in holdout)


class TestForecastVerdictAndSmallData:
    def test_verdict_early_on_empty_and_small_data(self, tmp_path):
        """Вердикт «рано» при малом объёме данных или пустой базе."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"

        # Пустая база
        rep_empty = forecast.train_and_eval(hist, f_dir)
        assert rep_empty["verdict"].startswith("рано")
        assert rep_empty["metrics"] is None
        assert not (f_dir / "model.pkl").exists()
        assert (f_dir / "report.json").exists()

        depart = date(2026, 10, 10)
        _insert_searches(hist, [
            ("LED", depart, date(2026, 10, 1), 10000),
            ("LED", depart, date(2026, 10, 4), 9000),
            ("LED", depart, date(2026, 10, 8), 12000),
        ])
        rep_small = forecast.train_and_eval(hist, f_dir, today=TODAY)
        assert rep_small["samples_total"] == 1
        assert rep_small["verdict"].startswith("рано")
        assert "нужно ещё" in rep_small["verdict"]
        assert rep_small["train_rows"] < forecast.MIN_TRAIN_ROWS
        assert rep_small["metrics"] is None

    def test_verdict_when_routes_insufficient(self, tmp_path):
        """Если строк достаточно, но уникальных маршрутов+вылетов меньше 20 -> вердикт о маршрутах, а не 0 ответов."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"
        # Девяти вылетов хватает на 612 ответов, но не на независимую проверку.
        _insert_searches(hist, [
            ("LED", depart, depart - timedelta(days=lead), 10000 if lead > 5 else 5000)
            for depart in (TODAY - timedelta(days=i) for i in range(1, 10))
            for lead in range(70, 0, -1)
        ])
        rep = forecast.train_and_eval(hist, f_dir, today=TODAY)
        assert rep["train_rows"] >= forecast.MIN_TRAIN_ROWS
        assert rep["test_rows"] == 0
        assert rep["train_routes"] == 9 < forecast.MIN_TRAIN_ROUTES
        assert "0 ответов" not in rep["verdict"]
        assert "маршрутов+вылетов" in rep["verdict"]
        assert f"нужно ещё {forecast.MIN_TRAIN_ROUTES - rep['train_routes']} маршрутов+вылетов" in rep["verdict"]

    def test_work_without_sklearn(self, tmp_path, monkeypatch):
        """Без scikit-learn модуль не падает и возвращает статус «sklearn не установлен» при достаточном объёме данных."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"
        _populate(hist)

        # Симулируем отсутствие sklearn
        monkeypatch.setitem(sys.modules, "sklearn", None)
        monkeypatch.setitem(sys.modules, "sklearn.ensemble", None)

        rep = forecast.train_and_eval(hist, f_dir, today=TODAY)
        assert rep["verdict"] == "sklearn не установлен"
        assert rep["train_rows"] >= forecast.MIN_TRAIN_ROWS
        assert rep["metrics"] is None
        assert _predict_current(hist, f_dir) is None

    def test_predict_drop_prob_depart_today_or_past(self, tmp_path):
        """Рейсы с вылетом сегодня или в прошлом возвращают None (не прогнозируются)."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"
        now_ts = datetime(2026, 11, 4, 12, 0).timestamp()

        # Рейс с вылетом сегодня
        q_today = Query(origin="MOW", destination="LED", depart=date(2026, 11, 4))
        assert forecast.predict_drop_prob(hist, q_today, forecast_dir=f_dir, now=now_ts) is None

        # Рейс с вылетом в прошлом
        q_past = Query(origin="MOW", destination="LED", depart=date(2026, 11, 3))
        assert forecast.predict_drop_prob(hist, q_past, forecast_dir=f_dir, now=now_ts) is None

        # Рейс без даты вылета
        q_none = Query(origin="MOW", destination="LED", depart=None)
        assert forecast.predict_drop_prob(hist, q_none, forecast_dir=f_dir, now=now_ts) is None


class TestForecastTrainingAndEvaluation:
    def test_model_better_on_strong_synthetic_signal(self, tmp_path):
        """Обучение на искусственном сигнале: модель обыгрывает базовые стратегии -> «лучше правил»."""
        pytest.importorskip("sklearn")
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"
        _populate(hist)
        rep = forecast.train_and_eval(hist, f_dir, today=TODAY)

        # Выборка достаточна: >= 500 train, >= 20 routes, >= 100 test
        assert rep["train_rows"] >= forecast.MIN_TRAIN_ROWS
        assert rep["train_routes"] >= forecast.MIN_TRAIN_ROUTES
        assert rep["test_rows"] >= forecast.MIN_TEST_ROWS
        assert rep["eligible"]["test_rows"] > 0
        assert rep["train_last_outcome"] < rep["test_from"]
        assert rep["cv_folds"] >= 2
        assert all(f["train_last_outcome"] < f["validation_from"] for f in rep["folds"])
        assert set(rep["validation"]) == {"logistic", "boosting"}
        assert 0 < rep["threshold"] <= 1

        # Модель должна легко уловить чёткий порог days_to_departure
        assert rep["verdict"] in ("лучше правил", "модель лучше")
        assert (f_dir / "model.pkl").exists()
        assert rep["metrics"] is not None

        m = rep["metrics"]["model"]
        b1 = rep["metrics"]["baseline_always_buy"]
        assert m == rep["metrics"][rep["algorithm"]]
        assert m["accuracy"] > b1["accuracy"]

        assert m["risk_pct"] < b1["risk_pct"]
        assert m["risk_pct"] < rep["metrics"]["baseline_rules"]["risk_pct"]
        assert 0 <= m["brier"] < 0.25
        assert m["roc_auc"] > 0.9 and m["average_precision"] > 0.9
        assert m["log_loss"] >= 0

        prob = _predict_current(hist, f_dir)
        assert prob is not None
        assert 0.0 <= prob <= 1.0

        # Проверяем формат совета людям: появляется строка с вероятностью
        adv = Advice(verdict="buy", text="Тест", confidence="высокая", model_prob=prob)
        lines = format_advice(adv)
        pct = round(prob * 100)
        assert f"Модель: вероятность, что подешевеет, {pct}%" in lines

    def test_weekly_forecast_for_departure_in_six_months(self, tmp_path):
        pytest.importorskip("sklearn")
        hist = PriceHistory(tmp_path / "history.sqlite")
        directory = tmp_path / "forecast"
        previous, searches = [], []
        for block in range(BLOCKS):
            for i in range(FLIGHTS_PER_BLOCK):
                start = TODAY - timedelta(days=25 * (BLOCKS - block) + i)
                depart = start + timedelta(days=185)
                previous.append(("LED", depart, start - timedelta(days=1), 5000))
                for day in range(16):
                    searches.append(("LED", depart, start + timedelta(days=day), 10000 if day < 7 else 5000))
        _insert_searches(hist, previous, sites="earlier_site", hours=range(9, 18))
        _insert_searches(hist, searches)
        report = forecast.train_and_eval(hist, directory, today=TODAY)
        assert report["horizon_days"] == 7
        assert report["eligible"]["bands"] == ["151-210"]
        assert report["train_last_depart"] > report["test_from"] > report["train_last_outcome"]
        assert _predict_current(hist, directory, days=180) is not None
        assert _predict_current(hist, directory, days=90) is None

    def test_rejected_candidate_is_only_used_in_shadow_mode(self, tmp_path, monkeypatch):
        pytest.importorskip("sklearn")
        hist = PriceHistory(tmp_path / "history.sqlite")
        directory = tmp_path / "forecast"
        _populate(hist)
        monkeypatch.setattr(forecast, "is_model_better", lambda *_: False)
        report = forecast.train_and_eval(hist, directory, today=TODAY)
        assert report["shadow_only"] and not (directory / "model.pkl").exists()
        assert _predict_current(hist, directory) is None
        assert _predict_current(hist, directory, shadow=True) is not None
        report["run_id"] = "different-model"
        forecast._save_report(report, directory)
        assert _predict_current(hist, directory, shadow=True) is None

    def test_model_not_better_on_constant_data(self, tmp_path):
        """Когда сигнал отсутствует (цена никогда не падает), модель не обыгрывает «всегда брать»."""
        pytest.importorskip("sklearn")
        hist = PriceHistory(tmp_path / "history.sqlite")
        f_dir = tmp_path / "forecast"
        _populate(hist, constant=True)
        rep = forecast.train_and_eval(hist, f_dir, today=TODAY)
        assert rep["train_rows"] >= forecast.MIN_TRAIN_ROWS
        assert rep["verdict"] in ("не лучше правил", "модель не лучше правил")
        assert not (f_dir / "model.pkl").exists()
        assert _predict_current(hist, f_dir) is None

    def test_report_routes_count_and_no_duplicate_db_queries(self, tmp_path, monkeypatch):
        """Все срезы берём из одного пакета поисков, без вызова route_stats на каждую строку."""
        pytest.importorskip("sklearn")
        hist = PriceHistory(tmp_path / "history.sqlite")
        _populate(hist)
        route_stats = Mock(wraps=hist.route_stats)
        monkeypatch.setattr(hist, "route_stats", route_stats)
        rep = forecast.train_and_eval(hist, tmp_path / "forecast", today=TODAY)
        assert rep["metrics"] is not None
        assert rep["routes_count"] == 2
        assert rep["train_routes"] + rep["test_routes"] == BLOCKS * FLIGHTS_PER_BLOCK
        route_stats.assert_not_called()

    def test_rebuild_all_route_daily_localtime(self, tmp_path):
        """rebuild_all_route_daily использует локальное время для группировки по суткам."""
        hist = PriceHistory(tmp_path / "history.sqlite")
        ts = datetime(2026, 10, 15, 23, 30).timestamp()
        _insert_price_raw(hist, "MOW", "LED", "2026-11-01", None, 1, 7500, ts, "s_local")
        written = hist.rebuild_all_route_daily()
        assert written >= 1


class TestForecastCLI:
    def test_cli_forecast_train_command(self, tmp_path, monkeypatch, capsys):
        """CLI-подкоманда forecast-train печатает отчёт в JSON."""
        monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("FORECAST_DIR", str(tmp_path / "forecast"))
        monkeypatch.setattr(sys, "argv", ["avia.cli", "forecast-train"])

        cli.main()
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert "verdict" in data
        assert "train_rows" in data


class TestForecastBotIntegration:
    def test_should_run_forecast_training(self, tmp_path):
        """Проверка логики запуска обучения модели в боте по расписанию."""
        from avia.bot import Bot
        from avia.config import Settings
        settings = Settings(
            sites=[],
            tg_token="dummy",
            tg_allowed_ids={1},
            storage_dir=tmp_path / "storage",
            forecast_dir=tmp_path / "forecast",
            forecast_enabled=True,
            forecast_retrain_days=7,
        )
        settings.storage_dir.mkdir(parents=True, exist_ok=True)
        bot = Bot(settings)

        # Отчёта ещё нет -> запуск при старте
        assert bot._should_run_forecast_training() is True

        # Создаём свежий отчёт
        f_dir = settings.forecast_dir
        f_dir.mkdir(parents=True, exist_ok=True)
        report_file = f_dir / "report.json"
        report_file.write_text("{}", encoding="utf-8")

        # После смены цели старый отчёт не должен задержать обучение.
        assert bot._should_run_forecast_training() is True
        report_file.write_text(json.dumps({"version": forecast.MODEL_VERSION}), encoding="utf-8")
        # Отчёт свежий (< 7 дней) -> не запускаем
        assert bot._should_run_forecast_training() is False

        # Выключенный forecast_enabled -> False
        bot.s.forecast_enabled = False
        assert bot._should_run_forecast_training() is False

    def test_collect_forecast_data_fallback(self, tmp_path):
        """Когда отчёта ещё нет, bot._collect_forecast_data() возвращает вердикт «рано» и число вылетов."""
        from avia.bot import Bot
        from avia.config import Settings
        from avia.history import PriceHistory
        settings = Settings(
            sites=[],
            tg_token="dummy",
            tg_allowed_ids={1},
            storage_dir=tmp_path / "storage",
            forecast_dir=tmp_path / "forecast",
            forecast_enabled=True,
        )
        settings.storage_dir.mkdir(parents=True, exist_ok=True)
        bot = Bot(settings)
        bot.history = PriceHistory(tmp_path / "storage" / "history.sqlite")

        # Добавим один вылетевший рейс в price_history
        ts = datetime(2026, 10, 1).timestamp()
        _insert_price_raw(bot.history, "MOW", "LED", "2026-10-15", None, 1, 5000, ts, "s1")

        data = bot._collect_forecast_data()
        assert "forecast" in data
        fc = data["forecast"]
        assert fc is not None
        assert fc["verdict"] == "рано: нужно ещё 500 ответов"
        assert fc["departed_flights_count"] == 1
        assert fc["trained_at"] is None
