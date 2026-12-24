"""Модель прогнозирования: упадёт ли минимальная цена маршрута на 5% и больше до вылета."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time as dt_time, timezone
import json
import logging
import os
from pathlib import Path
import pickle
import sqlite3
import statistics
import tempfile
import time
from typing import Any

from . import tp_recent
from .history import PriceHistory, _normalize_date
from .models import Query
from .tp_research import ObservationArchive, read_features

log = logging.getLogger(__name__)

MIN_TRAIN_ROWS = 500
MIN_TRAIN_ROUTES = 20
MIN_TEST_ROWS = 100
MIN_API_TRAIN = 50
MIN_API_TEST = 30
MIN_API_FLIGHTS = 10
PRICE_DROP_THRESHOLD = 0.05  # 5% и более

FEATURE_NAMES = [
    "days_to_departure",
    "depart_weekday",
    "obs_weekday",
    "depart_month",
    "obs_month",
    "is_weekend_depart",
    "is_weekend_obs",
    "price_rel_median",
    "trend_3d",
    "trend_7d",
    "spread_p25_median",
    "samples",
    "trip_duration_days",
    "is_round_trip",
]


@dataclass
class Observation:
    origin: str
    destination: str
    depart: date
    return_date: date | None
    adults: int
    obs_date: date
    min_price: int
    p25_price: float
    median_price: float
    samples: int
    label: int = 0
    subsequent_min: int | None = None
    subsequent_last: int | None = None

    @property
    def flight_key(self) -> tuple[str, str, str, str, int]:
        ret_str = self.return_date.isoformat() if self.return_date else ""
        return (self.origin, self.destination, self.depart.isoformat(), ret_str, self.adults)

    @property
    def as_of(self) -> datetime:
        # route_daily использует местные календарные сутки процесса.
        return datetime.combine(self.obs_date, dt_time.max).astimezone(timezone.utc)

    @property
    def query(self) -> Query:
        return Query(self.origin, self.destination, self.depart, adults=self.adults, return_date=self.return_date)


def _query_route_stats(history: PriceHistory | None, obs: Observation) -> dict | None:
    """Запрашивает срез статистики маршрута на момент замера obs без утечки будущего."""
    if history is None:
        return None
    try:
        return history.route_stats(obs.query, now=obs.as_of.timestamp())
    except Exception:
        return None


_UNSET = object()


def extract_features(
    obs: Observation,
    history: PriceHistory | None = None,
    precomputed_stats: Any = _UNSET,
) -> list[float]:
    """Извлекает числовые признаки для замера строго без утечки будущих данных."""
    days_to_dep = (obs.depart - obs.obs_date).days
    dep_w = obs.depart.weekday()
    obs_w = obs.obs_date.weekday()
    dep_m = obs.depart.month
    obs_m = obs.obs_date.month
    is_w_dep = 1.0 if dep_w >= 5 else 0.0
    is_w_obs = 1.0 if obs_w >= 5 else 0.0

    # Медиана, тренды, разброс и число замеров маршрута на момент замера (без заглядывания в будущее)
    if precomputed_stats is not _UNSET:
        stats = precomputed_stats
    elif history is not None:
        stats = _query_route_stats(history, obs)
    else:
        stats = None

    if stats and stats.get("median") and stats["median"] > 0:
        price_rel_med = float(obs.min_price) / float(stats["median"])
        p25_val = stats.get("p25")
        if p25_val is None or p25_val <= 0:
            p25_val = stats["median"]
        spread = float(p25_val) / float(stats["median"])
    elif obs.median_price > 0:
        price_rel_med = float(obs.min_price) / float(obs.median_price)
        spread = float(obs.p25_price) / float(obs.median_price)
    else:
        price_rel_med = 1.0
        spread = 1.0

    t3 = stats.get("trend_3d") if stats else None
    trend_3d = 1.0 if t3 == "up" else (-1.0 if t3 == "down" else 0.0)

    t7 = stats.get("trend_7d") if stats else None
    trend_7d = 1.0 if t7 == "up" else (-1.0 if t7 == "down" else 0.0)

    if stats and stats.get("samples") is not None:
        samples_val = float(max(1, stats["samples"]))
    else:
        samples_val = float(max(1, obs.samples))

    if obs.return_date:
        trip_days = float(max(0, (obs.return_date - obs.depart).days))
        is_rt = 1.0
    else:
        trip_days = 0.0
        is_rt = 0.0

    return [
        float(days_to_dep),
        float(dep_w),
        float(obs_w),
        float(dep_m),
        float(obs_m),
        float(is_w_dep),
        float(is_w_obs),
        float(price_rel_med),
        float(trend_3d),
        float(trend_7d),
        float(spread),
        float(samples_val),
        float(trip_days),
        float(is_rt),
    ]


def prepare_dataset(
    history: PriceHistory,
    today: date | None = None,
) -> list[Observation]:
    """Строит учебную таблицу с динамическим расчётом ответов (только depart < today)."""
    today_d = _normalize_date(today) or date.today()
    today_str = today_d.isoformat()

    # Сворачиваем неагрегированные дни из price_history в route_daily
    try:
        history.rebuild_all_route_daily()
    except Exception:
        log.exception("ошибка обновления route_daily перед формированием датасета")

    with history._connect() as db:
        rows = db.execute(
            "SELECT origin, destination, depart, return_date, adults, day, min_price, p25_price, median_price, samples "
            "FROM route_daily "
            "WHERE depart < ? "
            "ORDER BY origin, destination, depart, return_date, adults, day ASC",
            (today_str,),
        ).fetchall()

    if not rows:
        return []

    # Группируем по рейсам (origin, destination, depart, return_date, adults)
    flights: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        dep_d = _normalize_date(r[2])
        if dep_d is None or dep_d >= today_d:
            continue
        obs_d = _normalize_date(r[5])
        if obs_d is None or obs_d >= dep_d:
            continue  # замеры в день вылета или позже не являются прогнозом до вылета

        ret_d = _normalize_date(r[3])
        key = (r[0], r[1], dep_d.isoformat(), ret_d.isoformat() if ret_d else "", int(r[4]))
        if key not in flights:
            flights[key] = []
        flights[key].append({
            "origin": r[0],
            "destination": r[1],
            "depart": dep_d,
            "return_date": ret_d,
            "adults": int(r[4]),
            "obs_date": obs_d,
            "min_price": int(r[6]),
            "p25_price": float(r[7]),
            "median_price": float(r[8]),
            "samples": int(r[9]),
        })

    observations: list[Observation] = []
    for flight_rows in flights.values():
        flight_rows.sort(key=lambda x: x["obs_date"])
        n = len(flight_rows)
        for i, row in enumerate(flight_rows):
            p_obs = row["min_price"]
            subsequent = [flight_rows[j]["min_price"] for j in range(i + 1, n)]

            if subsequent:
                sub_min = min(subsequent)
                sub_last = subsequent[-1]
                # Упадёт минимум на 5%: (p_obs - sub_min) / p_obs >= 0.05
                drop_ratio = (p_obs - sub_min) / float(p_obs) if p_obs > 0 else 0.0
                label = 1 if drop_ratio >= PRICE_DROP_THRESHOLD else 0
            else:
                # Последний замер нужен для ответа на предыдущие. Его собственный исход неизвестен.
                sub_min = None
                sub_last = None
                label = 0

            observations.append(
                Observation(
                    origin=row["origin"],
                    destination=row["destination"],
                    depart=row["depart"],
                    return_date=row["return_date"],
                    adults=row["adults"],
                    obs_date=row["obs_date"],
                    min_price=p_obs,
                    p25_price=row["p25_price"],
                    median_price=row["median_price"],
                    samples=row["samples"],
                    label=label,
                    subsequent_min=sub_min,
                    subsequent_last=sub_last,
                )
            )

    return observations


def split_train_val(
    observations: list[Observation],
    train_ratio: float = 0.75,
) -> tuple[list[Observation], list[Observation]]:
    """Разбивка по времени/маршрутам: рейсы целиком в train или целиком в val, val — более поздние вылеты."""
    if not observations:
        return [], []

    flight_keys = sorted(
        list({obs.flight_key for obs in observations}),
        key=lambda k: (k[2], k[0], k[1], k[3], k[4]),
    )
    k_total = len(flight_keys)
    if k_total <= 1:
        return list(observations), []

    cutoff_idx = max(1, min(k_total - 1, int(round(k_total * train_ratio))))
    train_flights = set(flight_keys[:cutoff_idx])
    val_flights = set(flight_keys[cutoff_idx:])

    train_obs = [obs for obs in observations if obs.flight_key in train_flights]
    val_obs = [obs for obs in observations if obs.flight_key in val_flights]
    return train_obs, val_obs


def _forward_split(rows: list[Observation]) -> tuple[list[Observation], list[Observation]]:
    """К началу проверки уже известны все исходы обучения, даже на длинных горизонтах."""
    ordered = sorted(rows, key=lambda x: x.obs_date, reverse=True)
    if not ordered:
        return [], []
    flights = set()
    for i, row in enumerate(ordered, 1):
        flights.add(row.flight_key)
        if i >= MIN_TEST_ROWS and len(flights) >= MIN_API_FLIGHTS:
            break
    cutoff = row.obs_date
    return ([o for o in rows if o.depart < cutoff], [o for o in rows if o.obs_date >= cutoff])


def _latest_price(obs: Observation, stats: dict | None) -> Observation:
    """В истории человек видит минимум последней проверки, а не минимум всего дня."""
    price = (stats or {}).get("last_price")
    if not price or price <= 0 or obs.subsequent_min is None:
        return obs
    return replace(obs, min_price=price, label=int((price - obs.subsequent_min) / price >= PRICE_DROP_THRESHOLD))


def _price_features(obs: Observation, stats: dict | None) -> list[float]:
    """Короткая история не даёт оценить сезонность. Используем динамику внутри маршрута."""
    full = extract_features(obs, precomputed_stats=stats)
    stats = stats or {}
    low = stats.get("min")
    volatility = stats.get("volatility_pct")
    return [
        full[0], *full[7:],  # срок до вылета, уровень, динамика, разброс, замеры, тип поездки
        # У коротких рядов оба столбца могут быть пусты целиком. В sklearn 1.9.1
        # это ломает разбиение на интервалы. Значение -1 вне диапазона обоих признаков.
        obs.min_price / low if low and low > 0 else -1.0,
        float(volatility) if volatility is not None else -1.0,
    ]


def _api_features(db: sqlite3.Connection, q: Query, as_of: datetime, price: int) -> list[float] | None:
    if price <= 0 or not tp_recent.supported(q):
        return None
    data = read_features(db, q, as_of)
    if not data:
        return None
    return [data["tp_last_rub"] / price, data["tp_min_rub"] / price,
            data["tp_age_seconds"] / 3600, float(data["tp_samples"])]


def compute_metrics(
    y_true: list[int],
    y_pred: list[int],
    obs_prices: list[int],
    sub_min_prices: list[int],
    sub_last_prices: list[int],
) -> dict[str, float]:
    """Метрики классификации и средняя упущенная выгода при следовании совету."""
    total = len(y_true)
    if total == 0:
        return {
            "accuracy": 0.0,
            "precision": 0.0,
            "recall": 0.0,
            "missed_opportunity_pct": 0.0,
        }

    correct = sum(1 for yt, yp in zip(y_true, y_pred) if yt == yp)
    accuracy = correct / float(total)

    tp = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 1 and yp == 1)
    fp = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 0 and yp == 1)
    fn = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 1 and yp == 0)

    precision = tp / float(tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / float(tp + fn) if (tp + fn) > 0 else 0.0

    regrets: list[float] = []
    for yt, yp, p_obs, p_sub_min, p_sub_last in zip(
        y_true, y_pred, obs_prices, sub_min_prices, sub_last_prices
    ):
        if p_obs <= 0:
            regrets.append(0.0)
            continue
        if yp == 0:
            # Совет: брать сейчас. Если цена упала (yt == 1), упустили скидку
            if yt == 1 and p_sub_min < p_obs:
                regrets.append(((p_obs - p_sub_min) / float(p_obs)) * 100.0)
            else:
                regrets.append(0.0)
        else:
            # Совет: подождать. Если цена не упала, а выросла, переплатили
            if yt == 0 and p_sub_last > p_obs:
                regrets.append(((p_sub_last - p_obs) / float(p_obs)) * 100.0)
            else:
                regrets.append(0.0)

    missed_opp = statistics.mean(regrets) if regrets else 0.0

    return {
        "accuracy": round(accuracy, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "missed_opportunity_pct": round(missed_opp, 2),
    }


def is_model_better(
    model_m: dict[str, float],
    b1_m: dict[str, float],
    b2_m: dict[str, float],
) -> bool:
    """Модель лучше, только если обыгрывает обе базовые стратегии на отложенных данных."""
    # Обыгрывание по точности или по упущенной выгоде без просадки других метрик
    acc_m = model_m["accuracy"]
    loss_m = model_m["missed_opportunity_pct"]

    beats_b1 = (acc_m > b1_m["accuracy"] and loss_m <= b1_m["missed_opportunity_pct"]) or (
        loss_m < b1_m["missed_opportunity_pct"] and acc_m >= b1_m["accuracy"]
    )
    beats_b2 = (acc_m > b2_m["accuracy"] and loss_m <= b2_m["missed_opportunity_pct"]) or (
        loss_m < b2_m["missed_opportunity_pct"] and acc_m >= b2_m["accuracy"]
    )

    return beats_b1 and beats_b2


def _compare_api(
    directory: Path, base: Any, train: list[Observation], test: list[Observation],
    x_train: list[list[float]], x_test: list[list[float]], rules: list[int],
) -> tuple[dict, Any]:
    """Парное сравнение. Билет из кэша никогда не является ответом для обучения."""
    summary = {"active": False, "status": "накопление", "train_rows": 0, "test_rows": 0}
    if not (directory / ObservationArchive.FILENAME).is_file():
        return summary, None
    with ObservationArchive.reader(directory) as db:
        def features(row: Observation):
            return _api_features(db, row.query, row.as_of, row.min_price)

        extra_train = [features(o) for o in train]
        extra_test = [features(o) for o in test]
    matched = [o for o, extra in zip(train, extra_train) if extra]
    indices = [i for i, extra in enumerate(extra_test) if extra]
    check = [test[i] for i in indices]
    summary.update(train_rows=len(matched), test_rows=len(check),
                   train_flights=len({o.flight_key for o in matched}),
                   test_flights=len({o.flight_key for o in check}))
    if (len(matched) < MIN_API_TRAIN or len(check) < MIN_API_TEST
            or min(summary["train_flights"], summary["test_flights"]) < MIN_API_FLIGHTS
            or len({o.label for o in matched}) < 2 or len({o.label for o in check}) < 2):
        return summary, None

    from sklearn.base import clone

    # HistGradientBoosting различает отсутствующие данные и настоящие числовые значения.
    candidate = clone(base)
    candidate.fit([x + (f or [float("nan")] * 4) for x, f in zip(x_train, extra_train)],
                  [o.label for o in train])
    api_probs = candidate.predict_proba([x_test[i] + extra_test[i] for i in indices])[:, 1]
    base_probs = base.predict_proba([x_test[i] for i in indices])[:, 1]

    def score(probs):
        metrics = compute_metrics(
            [o.label for o in check], [int(p > 0.5) for p in probs], [o.min_price for o in check],
            [o.subsequent_min for o in check], [o.subsequent_last for o in check],
        )
        metrics["brier"] = round(statistics.mean((float(p) - o.label) ** 2 for p, o in zip(probs, check)), 6)
        return metrics

    current, proposed = score(base_probs), score(api_probs)
    rule_metrics, buy_metrics = score([rules[i] for i in indices]), score([0] * len(check))
    accepted = (is_model_better(proposed, current, rule_metrics)
                and is_model_better(proposed, current, buy_metrics)
                and proposed["brier"] <= current["brier"])
    summary.update(metrics={"base": current, "with_api": proposed, "rules": rule_metrics, "buy": buy_metrics},
                   active=accepted, status="в прогнозе" if accepted else "нет улучшения")
    return summary, candidate if accepted else None


def train_and_eval(
    history: PriceHistory,
    forecast_dir: Path | str,
    today: date | None = None,
    *,
    use_tp: bool = False,
) -> dict[str, Any]:
    """Обучает модель HistGradientBoostingClassifier и сравнивает с базовыми стратегиями."""
    f_dir = Path(forecast_dir)
    f_dir.mkdir(parents=True, exist_ok=True)
    today_d = _normalize_date(today) or date.today()

    # 1. Собираем учебную выборку
    raw = prepare_dataset(history, today=today_d)
    observations = [o for o in raw if o.subsequent_min is not None and o.min_price > 0]
    if use_tp:
        # У route_daily нет валюты, поэтому исключаем неоднозначные ключи целиком.
        with history._connect() as db:
            incompatible = set(db.execute(
                "SELECT DISTINCT origin, destination, depart, COALESCE(return_date, ''), adults "
                "FROM price_history WHERE currency != 'RUB' OR site = 'aviasales_cache'"
            ))
        observations = [o for o in observations if o.adults == 1 and o.flight_key not in incompatible]
        train_obs, val_obs = _forward_split(observations)
    else:
        train_obs, val_obs = split_train_val(observations)

    train_rows = len(train_obs)
    val_rows = len(val_obs)
    train_routes = len({obs.flight_key for obs in train_obs})
    val_routes = len({obs.flight_key for obs in val_obs})
    routes_count = len({(obs.origin, obs.destination) for obs in observations})
    departed_cnt = history.count_departed_flights(today_d)
    report = {
        "trained_at": datetime.now().isoformat(timespec="seconds"),
        "samples_total": len(observations),
        "unconfirmed": sum(o.subsequent_min is None for o in raw),
        "train_rows": train_rows, "test_rows": val_rows,
        "train_routes": train_routes, "test_routes": val_routes,
        "routes_count": routes_count, "departed_flights_count": departed_cnt,
        "metrics": None,
    }
    if use_tp:
        report["api"] = {"active": False, "status": "накопление"}
        report["test_from"] = min((o.obs_date.isoformat() for o in val_obs), default=None)
        report["train_last_depart"] = max((o.depart.isoformat() for o in train_obs), default=None)

    # 2. Проверка порогов достаточности данных
    if train_rows < MIN_TRAIN_ROWS or train_routes < MIN_TRAIN_ROUTES or val_rows < MIN_TEST_ROWS:
        if train_rows < MIN_TRAIN_ROWS:
            verdict = f"рано: нужно ещё {MIN_TRAIN_ROWS - train_rows} ответов"
        elif train_routes < MIN_TRAIN_ROUTES:
            verdict = f"рано: нужно ещё {MIN_TRAIN_ROUTES - train_routes} маршрутов+вылетов"
        elif val_rows < MIN_TEST_ROWS:
            verdict = f"рано: нужно ещё {MIN_TEST_ROWS - val_rows} ответов в проверке"
        else:
            verdict = "рано: недостаточно данных"
        report["verdict"] = verdict
        _save_report(report, f_dir)
        _remove_model(f_dir)
        return report

    # 3. Проверяем наличие scikit-learn (ленивый импорт) ТОЛЬКО при достаточном объёме данных
    try:
        from sklearn.ensemble import HistGradientBoostingClassifier
    except ImportError:
        report["verdict"] = "sklearn не установлен"
        _save_report(report, f_dir)
        _remove_model(f_dir)
        return report

    # 4. Извлекаем признаки (предварительный расчёт stats без дублирования запросов)
    train_stats = [_query_route_stats(history, obs) for obs in train_obs]
    if use_tp:
        train_obs = [_latest_price(o, st) for o, st in zip(train_obs, train_stats)]
    def vector(o, st):
        return _price_features(o, st) if use_tp else extract_features(o, precomputed_stats=st)

    X_train = [vector(obs, st) for obs, st in zip(train_obs, train_stats)]
    y_train = [obs.label for obs in train_obs]

    val_stats = [_query_route_stats(history, obs) for obs in val_obs]
    if use_tp:
        val_obs = [_latest_price(o, st) for o, st in zip(val_obs, val_stats)]
    X_val = [vector(obs, st) for obs, st in zip(val_obs, val_stats)]
    y_val = [obs.label for obs in val_obs]

    # 5. Обучаем HistGradientBoostingClassifier
    if use_tp:
        # У одного вылета много зависимых точек. Ограничиваем сложность обоих вариантов одинаково.
        model = HistGradientBoostingClassifier(
            random_state=42, max_leaf_nodes=5, min_samples_leaf=25, max_iter=45,
            learning_rate=0.07, l2_regularization=3.0, early_stopping=False,
        )
    else:
        model = HistGradientBoostingClassifier(random_state=42, max_iter=100, min_samples_leaf=10)
    model.fit(X_train, y_train)

    # Предсказания модели
    y_pred_model = [int(p) for p in model.predict(X_val)]

    # 6. Базовые стратегии
    # Базовая 1: «всегда брать сейчас» (прогноз «не упадёт» -> 0)
    y_pred_b1 = [0] * len(val_obs)

    # Базовая 2: правила из advice.py (используем уже вычисленный val_stats)
    from . import advice

    y_pred_b2: list[int] = []
    for obs, st in zip(val_obs, val_stats):
        d = (obs.depart - obs.obs_date).days
        adv = advice.build_advice(st, d)
        # Переводим совет «ждать» в 1 («упадёт»), остальное — 0
        if adv and adv.verdict == "wait":
            y_pred_b2.append(1)
        else:
            y_pred_b2.append(0)

    # 7. Расчёт метрик
    obs_prices = [obs.min_price for obs in val_obs]
    sub_min_prices = [obs.subsequent_min or obs.min_price for obs in val_obs]
    sub_last_prices = [obs.subsequent_last or obs.min_price for obs in val_obs]

    m_model = compute_metrics(y_val, y_pred_model, obs_prices, sub_min_prices, sub_last_prices)
    m_b1 = compute_metrics(y_val, y_pred_b1, obs_prices, sub_min_prices, sub_last_prices)
    m_b2 = compute_metrics(y_val, y_pred_b2, obs_prices, sub_min_prices, sub_last_prices)

    better = (len(set(y_train)) == 2 and len(set(y_val)) == 2 and is_model_better(m_model, m_b1, m_b2))
    verdict = "лучше правил" if better else "не лучше правил"

    report.update(verdict=verdict, metrics={
        "model": m_model, "baseline_always_buy": m_b1, "baseline_rules": m_b2,
    })
    if use_tp:
        candidate = None
        try:
            api, candidate = _compare_api(f_dir, model, train_obs, val_obs, X_train, X_val, y_pred_b2)
            report["api"] = api
        except Exception:
            log.exception("не удалось оценить признаки API")
            report["api"] = {"active": False, "status": "ошибка оценки"}
        leads = [(row.depart - row.obs_date).days for row in train_obs]
        report["lead_days"] = [min(leads), max(leads)]
        model = {"base": model if better else None, "tp": candidate, "features": "prices_v1",
                 "lead_days": report["lead_days"]}

    if better or report.get("api", {}).get("active"):
        _save_model(model, f_dir)
    else:
        _remove_model(f_dir)
    _save_report(report, f_dir)

    return report


def predict_drop_prob(
    history: PriceHistory,
    q: Query,
    stats: dict | None = None,
    forecast_dir: Path | str | None = None,
    now: float | None = None,
    *,
    use_tp: bool = False,
) -> float | None:
    """Вероятность падения цены по прошедшему проверку варианту, иначе None."""
    now_ts = time.time() if now is None else float(now)
    obs_d = datetime.fromtimestamp(now_ts).date()
    dep_d = _normalize_date(q.depart)
    if dep_d is None or dep_d <= obs_d:
        return None

    if forecast_dir is None:
        return None
    f_dir = Path(forecast_dir)
    rep = load_report(f_dir)
    if not rep:
        return None
    base_ok = rep.get("verdict") in ("лучше правил", "модель лучше")
    api_ok = use_tp and (rep.get("api") or {}).get("active")
    if not base_ok and not api_ok:
        return None

    model_path = f_dir / "model.pkl"
    if not model_path.exists():
        return None

    try:
        import sklearn  # noqa: F401
    except ImportError:
        return None

    try:
        with open(model_path, "rb") as f:
            model = pickle.load(f)
    except Exception:
        log.exception("ошибка загрузки модели прогноза")
        return None

    ret_d = _normalize_date(q.return_date)

    if stats is None and history is not None:
        try:
            stats = history.route_stats(q, now=now_ts)
        except Exception:
            stats = None

    min_p = stats.get("last_price") or stats.get("min") or 0 if stats else 0
    p25_p = float(stats.get("p25") or min_p) if stats else float(min_p)
    med_p = float(stats.get("median") or min_p) if stats else float(min_p)
    samples = int(stats.get("samples", 1)) if stats else 1

    dummy_obs = Observation(
        origin=q.origin,
        destination=q.destination,
        depart=dep_d,
        return_date=ret_d,
        adults=q.adults,
        obs_date=obs_d,
        min_price=int(min_p),
        p25_price=p25_p,
        median_price=med_p,
        samples=samples,
    )

    if isinstance(model, dict):
        if model.get("features") != "prices_v1" or not tp_recent.supported(q) or not min_p:
            return None
        low, high = model["lead_days"]
        if not low <= (dep_d - obs_d).days <= high:
            return None
        feat = _price_features(dummy_obs, stats)
        base = model["base"]
        if api_ok and model.get("tp") is not None:
            try:
                with ObservationArchive.reader(f_dir) as db:
                    extra = _api_features(db, q, datetime.fromtimestamp(now_ts, timezone.utc), int(min_p))
                if extra:
                    return float(model["tp"].predict_proba([feat + extra])[0][1])
            except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, RuntimeError, IndexError):
                log.warning("Признаки API недоступны, использую обычный прогноз")
        model = base
    else:
        feat = extract_features(dummy_obs, history=history, precomputed_stats=stats)
    if not base_ok or model is None:
        return None
    try:
        probs = model.predict_proba([feat])
        return float(probs[0][1])
    except Exception:
        log.exception("ошибка предсказания модели прогноза")
        return None


def load_report(forecast_dir: Path | str | None) -> dict[str, Any] | None:
    """Загружает сохранённый отчёт report.json из каталога прогноза."""
    if not forecast_dir:
        return None
    p = Path(forecast_dir) / "report.json"
    if not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _atomic_write(path: Path, data: bytes) -> None:
    # Обучение и открытие истории выполняются в разных потоках.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _save_report(report: dict[str, Any], forecast_dir: Path) -> None:
    _atomic_write(forecast_dir / "report.json", json.dumps(report, indent=2, ensure_ascii=False).encode())


def _save_model(model: Any, forecast_dir: Path) -> None:
    _atomic_write(forecast_dir / "model.pkl", pickle.dumps(model))


def _remove_model(forecast_dir: Path) -> None:
    p = forecast_dir / "model.pkl"
    if p.exists():
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
