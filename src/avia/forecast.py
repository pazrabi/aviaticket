"""Вероятность снижения цены сопоставимого тарифа в следующие семь календарных дней."""
from __future__ import annotations

import json
import logging
import os
import pickle
import sqlite3
import tempfile
import time
import uuid
from bisect import bisect_right
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import advice, tp_recent
from .forecast_features import (
    FEATURE_NAMES,
    LOOKBACK_DAYS,
    Observation,
    enrich,
    extract_features,  # noqa: F401 — публичный интерфейс модуля
)
from .forecast_training import compute_metrics, train_candidate
from .history import PriceHistory, _normalize_date
from .models import Query
from .tp_research import ObservationArchive, read_feature_batch, read_features

log = logging.getLogger(__name__)

MIN_TRAIN_ROWS = 500
MIN_TRAIN_ROUTES = 20
MIN_TEST_ROWS = 100
MIN_TEST_FLIGHTS = 10
MIN_RECENT_SEARCHES = 10
MIN_FOLD_ROWS = 50
MIN_API_TRAIN = 50
MIN_API_TEST = 30
MIN_API_FLIGHTS = 10
HORIZON_DAYS = 7
MIN_FUTURE_DAYS = 2
MAX_GAP_DAYS = 4
PRICE_DROP_THRESHOLD = 0.05
MODEL_VERSION = "searches_7d_v2"


def _searches(history: PriceHistory, *, until: float, since: date | None = None) -> list[Observation]:
    """Дневные минимумы без сведений о тарифе и валюте не годятся даже для признаков."""
    rows = []
    for r in history.get_forecast_searches(since=since, until=until):
        if r["currency"] != "RUB" or r["adults"] < 1 or r["price"] <= 0 or not r["sites"]:
            continue
        day = date.fromisoformat(r["day"])
        dep = date.fromisoformat(r["depart"])
        if day >= dep:
            continue
        rows.append(Observation(
            r["origin"], r["destination"], dep, _normalize_date(r["return_date"]), r["adults"],
            day, r["price"], r["price"], r["price"], 1,
            observed_at=r["observed_at"], baggage=r["baggage"], sites=r["sites"],
            second_price=r["second_price"], offers=r["offers"], search_id=r["search_id"],
        ))
    return rows


def _cheapest(rows: list[Observation]) -> list[Observation]:
    # Одна отправная цена на поиск, та же, что и на графике. Будущие цены
    # сравниваем в исходном классе багажа, даже если позже другой класс дешевле.
    best = {}
    for row in rows:
        key = row.flight_key, row.obs_date, row.search_id
        if key not in best or row.min_price < best[key].min_price:
            best[key] = row
    return sorted(best.values(), key=lambda o: o.observed_at)


def _label(rows: list[Observation], today: date) -> list[Observation]:
    series = defaultdict(list)
    for row in rows:
        series[row.flight_key, row.baggage, row.sites].append(row)
    candidates = _cheapest(rows)
    recent = defaultdict(deque)
    for obs in candidates:
        searches = recent[obs.flight_key]
        searches.append(obs.observed_at)
        while searches[0] < obs.observed_at - 30 * 86400:
            searches.popleft()
        obs.recent_searches = len(searches)
        end = min(obs.obs_date + timedelta(days=HORIZON_DAYS), obs.depart - timedelta(days=1))
        obs.window_end = end
        if end >= today or (end - obs.obs_date).days < MIN_FUTURE_DAYS:
            continue
        same = series[obs.flight_key, obs.baggage, obs.sites]
        start = bisect_right(same, obs.obs_date, key=lambda row: row.obs_date)
        stop = bisect_right(same, end, lo=start, key=lambda row: row.obs_date)
        future = same[start:stop]
        days = list(dict.fromkeys(o.obs_date for o in future))
        # Симметричное требование покрытия для обоих классов. Даже обнаруженная
        # скидка не «закрывает» дырявое окно раньше, чем отрицательный пример.
        if (len(days) < MIN_FUTURE_DAYS or (end - days[-1]).days > 1
                or any((b - a).days > MAX_GAP_DAYS for a, b in zip([obs.obs_date] + days, days))):
            continue
        obs.subsequent_min = min(o.min_price for o in future)
        obs.subsequent_last = future[-1].min_price
        first = next((o.min_price for o in future
                      if (obs.min_price - o.min_price) / obs.min_price >= PRICE_DROP_THRESHOLD), None)
        obs.label = int(first is not None)
        obs.purchase_price = first or obs.subsequent_last
    return candidates


def _dataset(history: PriceHistory, today: date) -> list[Observation]:
    history.rebuild_all_route_daily()
    cutoff = datetime.combine(today, datetime.min.time()).timestamp()
    rows = _searches(history, until=cutoff - 1e-6)
    enrich(rows)
    return _label(rows, today)


def prepare_dataset(history: PriceHistory, today: date | None = None) -> list[Observation]:
    """Размеченные поиски с завершённым окном, включая ещё не вылетевшие рейсы."""
    return [o for o in _dataset(history, _normalize_date(today) or date.today()) if o.label is not None]


def _partition(rows: list[Observation], check: list[Observation], *, min_rows=1, min_flights=1):
    """На момент первого прогноза должны быть известны все обучающие исходы."""
    cutoff = min(o.obs_date for o in check)
    earlier = [o for o in rows if o.window_end < cutoff]
    held_out = {o.flight_key for o in check}
    # Иначе из обучения пропадают почти все дальние вылеты, ещё наблюдаемые
    # в период проверки. Делим такие вылеты целиком, не глядя на исходы.
    overlap = held_out.intersection(o.flight_key for o in earlier)
    keep = set(sorted(overlap, key=lambda k: (k[2], k))[1::2])
    reduced = [o for o in check if o.flight_key not in keep]
    if len(reduced) >= min_rows and len(held_out - keep) >= min_flights:
        check = reduced
        held_out -= keep
    return [o for o in earlier if o.flight_key not in held_out], check


def _forward_split(rows: list[Observation]) -> tuple[list[Observation], list[Observation]]:
    ordered = sorted(rows, key=lambda x: x.obs_date, reverse=True)
    flights = set()
    for i, row in enumerate(ordered, 1):
        flights.add(row.flight_key)
        if i >= MIN_TEST_ROWS and len(flights) >= MIN_TEST_FLIGHTS:
            first = min(row.obs_date, ordered[0].obs_date - timedelta(days=6))
            check = [o for o in rows if o.obs_date >= first]
            return _partition(rows, check, min_rows=MIN_TEST_ROWS, min_flights=MIN_TEST_FLIGHTS)
    return rows, []


def _folds(rows: list[Observation]) -> list[tuple[list[Observation], list[Observation]]]:
    """Расширяющееся окно внутри обучения. Финальная проверка сюда не попадает."""
    days = sorted({o.obs_date for o in rows})
    blocks = [days[i * len(days) // 5:(i + 1) * len(days) // 5] for i in range(1, 5)]
    folds = []
    for block in blocks:
        if not block:
            continue
        val = [o for o in rows if block[0] <= o.obs_date <= block[-1]]
        train, val = _partition(rows, val)
        if len(train) >= MIN_FOLD_ROWS and len({o.label for o in train}) == 2:
            folds.append((train, val))
    return folds


def _rules(rows):
    decisions = []
    for o in rows:
        rec = advice.build_advice(o.stats, (o.depart - o.obs_date).days, curve=o.curve)
        decisions.append(int(rec is not None and rec.verdict == "wait"))
    return decisions


def is_model_better(model: dict, *baselines: dict) -> bool:
    """Нужна победа без роста потерь и без ухудшения точности."""
    for other in baselines:
        if model["risk_pct"] > other["risk_pct"]:
            return False
        loss = model["missed_opportunity_pct"] - other["missed_opportunity_pct"]
        accuracy = model["accuracy"] - other["accuracy"]
        if loss > 0 or accuracy < 0 or (loss == 0 and accuracy == 0):
            return False
    return True


def _api_vector(data: dict, price: int) -> list[float]:
    return [data["tp_last_rub"] / price, data["tp_min_rub"] / price,
            data["tp_age_seconds"] / 3600, float(data["tp_samples"])]


def _compare_api(directory, base, train, test):
    """Вариант с API проходит собственную калибровку и парную проверку."""
    summary = {"active": False, "status": "накопление", "train_rows": 0, "test_rows": 0}
    if not (directory / ObservationArchive.FILENAME).is_file():
        return summary, None
    rows = [o for o in train + test if tp_recent.supported(o.query)]
    with ObservationArchive.reader(directory) as db:
        data = read_feature_batch(db, [(o.query, o.as_of) for o in rows])
    extra = {id(o): _api_vector(d, o.min_price) for o, d in zip(rows, data) if d}
    matched = [o for o in train if id(o) in extra]
    check = [o for o in test if id(o) in extra]
    summary.update(train_rows=len(matched), test_rows=len(check),
                   train_flights=len({o.flight_key for o in matched}),
                   test_flights=len({o.flight_key for o in check}))
    folds = _folds(matched)
    if (len(matched) < MIN_API_TRAIN or len(check) < MIN_API_TEST
            or min(summary["train_flights"], summary["test_flights"]) < MIN_API_FLIGHTS
            or len(folds) < 2 or len({o.label for _, block in folds for o in block}) < 2
            or len({o.label for o in check}) < 2):
        return summary, None
    candidate, _ = train_candidate("boosting", matched, folds, extra)
    current = base.evaluate(check)
    proposed = candidate.evaluate(check, extra)
    rule_metrics = compute_metrics(check, _rules(check))
    buy_metrics = compute_metrics(check, [0] * len(check))
    eligible = _eligible(matched, check, candidate, extra, base)
    accepted = (eligible["passed"] and is_model_better(proposed, current, rule_metrics, buy_metrics)
                and proposed["brier"] <= current["brier"])
    summary.update(metrics={"base": current, "with_api": proposed, "rules": rule_metrics, "buy": buy_metrics},
                   eligible=eligible, threshold=candidate.threshold, cv_folds=len(folds), lead_days=_leads(matched),
                   active=accepted, status="в прогнозе" if accepted else "нет улучшения")
    return summary, candidate if accepted else None


def _leads(rows):
    days = [(o.depart - o.obs_date).days for o in rows]
    return [min(days), max(days)]


def _lead_band(days: int) -> str:
    low = 3
    for high in (7, 14, 30, 60, 90, 120, 150, 210):
        if days <= high:
            return f"{low}-{high}"
        low = high + 1
    return "211+"


def _eligible(train, test, candidate, extra=None, base=None):
    """Отдельная проверка в доступных диапазонах с историей как у пользователей."""
    def band(o):
        return _lead_band((o.depart - o.obs_date).days)

    coverage = defaultdict(set)
    for row in train:
        coverage[band(row)].add(row.flight_key)
    warm = [o for o in test if o.recent_searches >= MIN_RECENT_SEARCHES]
    checked = defaultdict(set)
    for row in warm:
        checked[band(row)].add(row.flight_key)
    allowed = sorted((k for k in coverage if len(coverage[k]) >= 10 and len(checked[k]) >= 5),
                     key=lambda k: int(k.rstrip("+").split("-")[0]))
    low, high = _leads(train)
    rows = [o for o in warm if band(o) in allowed and low <= (o.depart - o.obs_date).days <= high]
    flights = len({o.flight_key for o in rows})
    result = {
        "test_rows": len(rows), "test_flights": flights, "bands": allowed, "passed": False,
        "coverage": {k: {"train_flights": len(coverage[k]), "test_flights": len(checked[k])}
                     for k in sorted(coverage.keys() | checked.keys())},
    }
    if not rows:
        return result
    model = candidate.evaluate(rows, extra)
    buy = compute_metrics(rows, [0] * len(rows))
    rules = compute_metrics(rows, _rules(rows))
    baselines = {"baseline_always_buy": buy, "baseline_rules": rules}
    if base is not None:
        baselines["base"] = base.evaluate(rows)
    result["metrics"] = {"model": model, **baselines}
    result["passed"] = (flights >= MIN_TEST_FLIGHTS and len({o.label for o in rows}) == 2
                        and is_model_better(model, *baselines.values()) and model["brier"] < 0.25
                        and (base is None or model["brier"] <= baselines["base"]["brier"]))
    return result


def _evaluate(report, train, test, folds, directory, use_tp):
    # Выбор алгоритма и порогов полностью завершается до расчёта метрик на тесте.
    candidates = {name: train_candidate(name, train, folds) for name in ("logistic", "boosting")}
    name = min(candidates, key=lambda k: (candidates[k][1]["brier"], candidates[k][1]["risk_pct"]))
    base = candidates[name][0]
    metrics = {k: model.evaluate(test) for k, (model, _) in candidates.items()}
    buy = compute_metrics(test, [0] * len(test))
    rules = compute_metrics(test, _rules(test))
    score = metrics[name]
    eligible = _eligible(train, test, base)
    better = eligible["passed"] and is_model_better(score, buy, rules)
    report.update(
        algorithm=name, threshold=base.threshold, lead_days=_leads(train), eligible=eligible,
        validation={k: m for k, (_, m) in candidates.items()},
        metrics={**metrics, "model": score, "baseline_always_buy": buy, "baseline_rules": rules},
        verdict="лучше правил" if better else "не лучше правил",
    )
    api = None
    if use_tp:
        try:
            report["api"], api = _compare_api(directory, base, train, test)
        except Exception:
            log.exception("не удалось оценить признаки API")
            report["api"] = {"active": False, "status": "ошибка оценки"}
    return base, api


def train_and_eval(
    history: PriceHistory,
    forecast_dir: Path | str,
    today: date | None = None,
    *,
    use_tp: bool = False,
) -> dict[str, Any]:
    """Обучение на сопоставимых ценах продавцов и независимая проверка на последних датах."""
    directory = Path(forecast_dir)
    directory.mkdir(parents=True, exist_ok=True)
    today = _normalize_date(today) or date.today()
    # Для показа и проверки используем одну аудиторию. Групповые поиски
    # участвуют в расчёте контекста направления на одного пассажира.
    raw = [o for o in _dataset(history, today) if o.adults == 1]
    rows = [o for o in raw if o.label is not None]
    # Ближе к сегодняшней дате ответ известен только у скорых вылетов.
    mature = [o for o in rows if (today - o.obs_date).days > HORIZON_DAYS]
    train, test = _forward_split(mature)
    folds = _folds(train)
    n_flights = len({o.flight_key for o in train})
    report = {
        "trained_at": datetime.now().isoformat(timespec="seconds"),
        "version": MODEL_VERSION, "run_id": uuid.uuid4().hex,
        "horizon_days": HORIZON_DAYS, "features": ["origin", "destination", *FEATURE_NAMES],
        "samples_total": len(rows), "unconfirmed": len(raw) - len(rows),
        "train_rows": len(train), "test_rows": len(test),
        "excluded_from_split": len(rows) - len(train) - len(test),
        "train_routes": n_flights, "test_routes": len({o.flight_key for o in test}),
        "routes_count": len({(o.origin, o.destination) for o in rows}),
        "departed_flights_count": history.count_departed_flights(today),
        "test_from": min((o.obs_date.isoformat() for o in test), default=None),
        "train_last_depart": max((o.depart.isoformat() for o in train), default=None),
        "train_last_outcome": max((o.window_end.isoformat() for o in train), default=None),
        "cv_folds": len(folds),
        "folds": [{"train_rows": len(a), "validation_rows": len(b),
                   "train_last_outcome": max(o.window_end for o in a).isoformat(),
                   "validation_from": min(o.obs_date for o in b).isoformat(),
                   "validation_to": max(o.obs_date for o in b).isoformat()} for a, b in folds],
        "metrics": None,
    }
    if use_tp:
        report["api"] = {"active": False, "status": "накопление"}
    base = api = None
    if len(train) < MIN_TRAIN_ROWS:
        report["verdict"] = f"рано: нужно ещё {MIN_TRAIN_ROWS - len(train)} ответов"
    elif n_flights < MIN_TRAIN_ROUTES:
        report["verdict"] = f"рано: нужно ещё {MIN_TRAIN_ROUTES - n_flights} маршрутов+вылетов"
    elif len(test) < MIN_TEST_ROWS:
        report["verdict"] = "рано: недостаточно вылетов для независимой проверки"
    else:
        try:
            import sklearn
            from threadpoolctl import threadpool_limits
        except ImportError:
            report["verdict"] = "sklearn не установлен"
        else:
            report["sklearn"] = sklearn.__version__
            if len({o.label for o in train}) < 2:
                report["verdict"] = "не лучше правил"
            elif len(folds) < 2 or len({o.label for _, block in folds for o in block}) < 2:
                report["verdict"] = "рано: мало периодов с подтверждёнными исходами для калибровки"
            else:
                with threadpool_limits(limits=1):
                    base, api = _evaluate(report, train, test, folds, directory, use_tp)
    accepted = report["verdict"] == "лучше правил"
    report["shadow_only"] = base is not None and not accepted
    # В основном файле никогда нет кандидата, не прошедшего проверку.
    _write_models(directory / "model.pkl", report["run_id"], base if accepted else None, api)
    _write_models(directory / "shadow.pkl", report["run_id"], base if report["shadow_only"] else None)
    _save_report(report, directory)
    return report


def predict_drop_prob(
    history: PriceHistory,
    q: Query,
    stats: dict | None = None,
    forecast_dir: Path | str | None = None,
    now: float | None = None,
    *,
    use_tp: bool = False,
    shadow: bool = False,
) -> float | None:
    """Прогноз от фактического замера. Непроверенные модели и старый формат не используем."""
    now = time.time() if now is None else float(now)
    today = datetime.fromtimestamp(now).date()
    if not forecast_dir or not tp_recent.supported(q):
        return None
    lead = (q.depart - today).days
    if lead <= MIN_FUTURE_DAYS:
        return None
    directory = Path(forecast_dir)
    report = load_report(directory)
    if not report or report.get("version") != MODEL_VERSION:
        return None
    api = report.get("api") or {}
    band = _lead_band(lead)
    base_ok = report.get("verdict") == "лучше правил" and band in report.get("eligible", {}).get("bands", [])
    api_ok = use_tp and api.get("active") and band in api.get("eligible", {}).get("bands", [])
    shadow_only = shadow and report.get("shadow_only")
    if not base_ok and not api_ok and not shadow_only:
        return None
    path = directory / ("shadow.pkl" if shadow_only else "model.pkl")
    if not path.is_file():
        return None

    try:
        import sklearn
        from threadpoolctl import threadpool_limits

        if report.get("sklearn") != sklearn.__version__:
            return None
        with path.open("rb") as f:
            model = pickle.load(f)
        if (model.get("version") != MODEL_VERSION or model["run_id"] != report["run_id"]
                or model["file"] != path.name):
            return None
        low, high = report["lead_days"]
        if not low <= lead <= high:
            return None
        rows = _searches(history, since=today - timedelta(days=LOOKBACK_DAYS), until=now)
        relevant = [o for o in rows if o.obs_date == today and o.query == q]
        if not relevant:
            return None
        obs = _cheapest(relevant)[-1]
        if stats is not None and (stats.get("last_price") != obs.min_price
                                  or stats.get("observed_at", obs.observed_at) != obs.observed_at):
            return None
        enrich(rows, target=obs)
        with threadpool_limits(limits=1):
            if api_ok and model["tp"] is not None:
                try:
                    low, high = api["lead_days"]
                    if low <= lead <= high:
                        with ObservationArchive.reader(directory) as db:
                            data = read_features(db, q, obs.as_of, valid_at=now)
                        if data:
                            extra = {id(obs): _api_vector(data, obs.min_price)}
                            return float(model["tp"].probabilities([obs], extra)[0])
                except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, RuntimeError, IndexError):
                    log.warning("Признаки API недоступны, использую обычный прогноз")
            if (base_ok or shadow_only) and model["base"] is not None:
                return float(model["base"].probabilities([obs])[0])
    except ImportError:
        return None
    except Exception:
        log.exception("Ошибка прогноза по истории цен")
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
            data = json.load(f)
            return data if isinstance(data, dict) else None
    except (ValueError, OSError):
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


def _write_models(path: Path, run_id: str, base, api=None) -> None:
    if base is not None or api is not None:
        bundle = {"version": MODEL_VERSION, "run_id": run_id, "file": path.name, "base": base, "tp": api}
        _atomic_write(path, pickle.dumps(bundle))
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Не удалось удалить предыдущую модель")
