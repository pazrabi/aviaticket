"""Прогноз изменения цены сопоставимого тарифа на нескольких сроках до вылета."""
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
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import advice, tp_recent
from .forecast_features import (
    FEATURE_NAMES,
    LOOKBACK_DAYS,
    Observation,
    common_site_min,
    enrich,
    extract_features,  # noqa: F401 — публичный интерфейс модуля
)
from .forecast_outcomes import MINIMUMS, QUANTILES, RISE_THRESHOLD_PCT, train_outcomes
from .forecast_training import (
    _matrix,
    compute_metrics,
    prior_baseline_brier,
    summarize_decisions,
    train_candidate,
    weights,
)
from .history import CACHED_PRICE_SITES, PriceHistory, _normalize_date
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
MODEL_VERSION = "searches_multi_v3"
HORIZONS = (HORIZON_DAYS, 14, 30, 60, None)


def _searches(history: PriceHistory, *, until: float, since: date | None = None) -> list[Observation]:
    """Дневные минимумы без сведений о тарифе и валюте не годятся даже для признаков."""
    rows = []
    for r in history.get_forecast_searches(since=since, until=until):
        if r["currency"] != "RUB" or not 1 <= r["adults"] <= 9 or r["price"] <= 0 or not r["sites"]:
            continue
        # В старых сводках цена могла относиться к кэшу одного из продавцов.
        if any(site in CACHED_PRICE_SITES for site in r["sites"].split(",")):
            continue
        day = date.fromisoformat(r["day"])
        dep = date.fromisoformat(r["depart"])
        ret = _normalize_date(r["return_date"])
        if day >= dep or (ret and ret <= dep):
            continue
        keys = r.keys()
        raw_site_mins = r["site_min_prices"] if "site_min_prices" in keys else None
        site_min_prices = None
        if raw_site_mins:
            try:
                parsed = json.loads(raw_site_mins)
                if isinstance(parsed, dict) and parsed:
                    site_min_prices = {str(k): int(v) for k, v in parsed.items()}
            except (ValueError, TypeError):
                site_min_prices = None
        rows.append(Observation(
            r["origin"], r["destination"], dep, ret, r["adults"],
            day, r["price"], r["price"], r["price"], 1,
            observed_at=r["observed_at"], baggage=r["baggage"], sites=r["sites"],
            second_price=r["second_price"], third_price=r["third_price"],
            offers=r["offers"], search_id=r["search_id"],
            site_min_prices=site_min_prices,
            cheapest_site=r["cheapest_site"] if "cheapest_site" in keys else None,
            cheapest_airline=r["cheapest_airline"] if "cheapest_airline" in keys else None,
            cheapest_flight_no=r["cheapest_flight_no"] if "cheapest_flight_no" in keys else None,
            cheapest_depart_hour=r["cheapest_depart_hour"] if "cheapest_depart_hour" in keys else None,
            cheapest_transfers=r["cheapest_transfers"] if "cheapest_transfers" in keys else None,
            cheapest_duration_min=r["cheapest_duration_min"] if "cheapest_duration_min" in keys else None,
            carrier_count=r["carrier_count"] if "carrier_count" in keys else None,
            p50_offer_price=r["p50_offer_price"] if "p50_offer_price" in keys else None,
            direct_min_price=r["direct_min_price"] if "direct_min_price" in keys else None,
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


def supported(q: Query) -> bool:
    """История продавцов содержит итог за группу. Кэш API применим только к одному взрослому."""
    return (type(q.adults) is int and 1 <= q.adults <= 9
            and tp_recent.supported(replace(q, adults=1)))


def _duration(lead: int, horizon: int | None) -> int | None:
    available = lead - 1
    if available < MIN_FUTURE_DAYS:
        return None
    if horizon is None:
        return available
    # Последнюю неполную неделю рассматриваем отдельно от длинных окон.
    if horizon == HORIZON_DAYS:
        return min(horizon, available)
    return horizon if horizon <= available else None


class _SearchHistory:
    """Один набор срезов и один индекс будущих цен на все сроки прогноза."""

    def __init__(self, history: PriceHistory, today: date):
        self.today = today
        history.rebuild_all_route_daily()
        cutoff = datetime.combine(today, datetime.min.time()).timestamp()
        rows = _searches(history, until=cutoff - 1e-6)
        enrich(rows)
        self.candidates = _cheapest(rows)
        self.series = defaultdict(list)
        self.flight_series = defaultdict(list)
        for row in rows:
            self.series[row.flight_key, row.baggage, row.sites].append(row)
            self.flight_series[row.flight_key, row.baggage].append(row)
        recent = defaultdict(deque)
        for obs in self.candidates:
            searches = recent[obs.flight_key]
            searches.append(obs.observed_at)
            while searches[0] < obs.observed_at - 30 * 86400:
                searches.popleft()
            obs.recent_searches = len(searches)

    def labelled(self, horizon: int | None) -> list[Observation]:
        if horizon not in HORIZONS:
            raise ValueError("Неизвестный срок прогноза")
        rows = []
        for obs in self.candidates:
            duration = _duration((obs.depart - obs.obs_date).days, horizon)
            if duration is None:
                continue
            end = obs.obs_date + timedelta(days=duration)
            if end >= self.today:
                continue
            use_common = bool(obs.site_min_prices)
            same = (self.flight_series[obs.flight_key, obs.baggage] if use_common
                    else self.series[obs.flight_key, obs.baggage, obs.sites])
            start = bisect_right(same, obs.obs_date, key=lambda row: row.obs_date)
            stop = bisect_right(same, end, lo=start, key=lambda row: row.obs_date)
            if stop - start < MIN_FUTURE_DAYS:
                continue
            if use_common:
                paired = []
                for fut in same[start:stop]:
                    pair = common_site_min(obs, fut)
                    if pair is not None:
                        paired.append((fut, pair[0], pair[1]))
                if len(paired) < MIN_FUTURE_DAYS or (end - paired[-1][0].obs_date).days > 1:
                    continue
                days = list(dict.fromkeys(fut.obs_date for fut, _, _ in paired))
                if (len(days) < MIN_FUTURE_DAYS or
                        any((b - a).days > MAX_GAP_DAYS for a, b in zip([obs.obs_date] + days, days))):
                    continue
                first = next(
                    (fut_p for _, obs_p, fut_p in paired
                     if (obs_p - fut_p) / obs_p >= PRICE_DROP_THRESHOLD),
                    None,
                )
                future_prices = [fut_p for _, _, fut_p in paired]
                rows.append(replace(
                    obs, window_end=end, label=int(first is not None),
                    subsequent_min=min(future_prices), subsequent_last=future_prices[-1],
                    purchase_price=first or future_prices[-1],
                ))
                continue
            if (end - same[stop - 1].obs_date).days > 1:
                continue
            future = same[start:stop]
            days = list(dict.fromkeys(o.obs_date for o in future))
            # Найденная скидка не закрывает окно с большими пробелами в наблюдениях.
            if (len(days) < MIN_FUTURE_DAYS or
                    any((b - a).days > MAX_GAP_DAYS for a, b in zip([obs.obs_date] + days, days))):
                continue
            first = next((o.min_price for o in future
                          if (obs.min_price - o.min_price) / obs.min_price >= PRICE_DROP_THRESHOLD), None)
            # Метки и будущие цены разных горизонтов никогда не меняют исходную точку.
            rows.append(replace(
                obs, window_end=end, label=int(first is not None),
                subsequent_min=min(o.min_price for o in future), subsequent_last=future[-1].min_price,
                purchase_price=first or future[-1].min_price,
            ))
        return rows


def prepare_dataset(
    history: PriceHistory, today: date | None = None, *, horizon_days: int | None = HORIZON_DAYS,
) -> list[Observation]:
    """Завершённые наблюдения. При horizon_days=None ждём весь период до вылета."""
    return _SearchHistory(history, _normalize_date(today) or date.today()).labelled(horizon_days)


def _partition(rows: list[Observation], check: list[Observation], *, min_rows=1, min_flights=1):
    """На момент первого прогноза должны быть известны все обучающие исходы."""
    cutoff = min(o.obs_date for o in check)
    earlier = [o for o in rows if o.window_end < cutoff]
    held_out = {o.departure_key for o in check}
    # Иначе из обучения пропадают почти все дальние вылеты, ещё наблюдаемые
    # в период проверки. Делим такие вылеты целиком, не глядя на исходы.
    overlap = held_out.intersection(o.departure_key for o in earlier)
    keep = set(sorted(overlap, key=lambda k: (k[2], k))[1::2])
    reduced = [o for o in check if o.departure_key not in keep]
    if len(reduced) >= min_rows and len(held_out - keep) >= min_flights:
        check = reduced
        held_out -= keep
    return [o for o in earlier if o.departure_key not in held_out], check


def _forward_split(rows: list[Observation]) -> tuple[list[Observation], list[Observation]]:
    ordered = sorted(rows, key=lambda x: x.obs_date, reverse=True)
    flights = set()
    for i, row in enumerate(ordered, 1):
        flights.add(row.departure_key)
        if i >= MIN_TEST_ROWS and len(flights) >= MIN_TEST_FLIGHTS:
            first = min(row.obs_date, ordered[0].obs_date - timedelta(days=6))
            check = [o for o in rows if o.obs_date >= first]
            return _partition(rows, check, min_rows=MIN_TEST_ROWS, min_flights=MIN_TEST_FLIGHTS)
    return rows, []


def _folds(rows: list[Observation], *, require_drop_classes=True) -> list[tuple[list[Observation], list[Observation]]]:
    """Расширяющееся окно внутри обучения. Финальная проверка сюда не попадает."""
    days = sorted({o.obs_date for o in rows})
    blocks = [days[i * len(days) // 5:(i + 1) * len(days) // 5] for i in range(1, 5)]
    folds = []
    for block in blocks:
        if not block:
            continue
        val = [o for o in rows if block[0] <= o.obs_date <= block[-1]]
        train, val = _partition(rows, val)
        if len(train) >= MIN_FOLD_ROWS and (not require_drop_classes or len({o.label for o in train}) == 2):
            folds.append((train, val))
    return folds


def _rules(rows):
    decisions = []
    for o in rows:
        rec = advice.build_advice(o.stats, (o.depart - o.obs_date).days, curve=o.curve)
        decisions.append(int(rec is not None and rec.verdict == "wait"))
    return decisions


def is_model_better(model: dict, *baselines: dict) -> bool:
    """Экономическая победа: риск не выше каждого бейслайна, а при равенстве риска — лучше потери или точность."""
    for other in baselines:
        if model["risk_pct"] > other["risk_pct"]:
            return False
        if model["risk_pct"] < other["risk_pct"]:
            continue
        if model["missed_opportunity_pct"] > other["missed_opportunity_pct"]:
            return False
        if (model["missed_opportunity_pct"] == other["missed_opportunity_pct"]
                and model["accuracy"] <= other["accuracy"]):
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
                   train_flights=len({o.departure_key for o in matched}),
                   test_flights=len({o.departure_key for o in check}))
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


def _segment(q: Query) -> str:
    return f"{q.adults}-{'round' if q.return_date else 'oneway'}"


def _segments(train, test):
    """Допуск по числу пассажиров, типу поездки и наблюдавшемуся сроку до вылета."""
    groups = defaultdict(list)
    for o in train:
        groups[_segment(o.query)].append(o)
    warm = defaultdict(list)
    for o in test:
        if o.recent_searches >= MIN_RECENT_SEARCHES:
            warm[_segment(o.query)].append(o)
    for key, train_rows in groups.items():
        low, high = _leads(train_rows)
        coverage = defaultdict(set)
        checked = defaultdict(set)
        for o in train_rows:
            coverage[_lead_band((o.depart - o.obs_date).days)].add(o.departure_key)
        candidates = [o for o in warm[key] if low <= (o.depart - o.obs_date).days <= high]
        for o in candidates:
            checked[_lead_band((o.depart - o.obs_date).days)].add(o.departure_key)
        bands = [k for k in coverage if len(coverage[k]) >= 10 and len(checked[k]) >= 5]
        rows = [o for o in candidates if _lead_band((o.depart - o.obs_date).days) in bands]
        yield key, rows, {
            "bands": sorted(bands), "lead_days": [low, high],
            "train_flights": len({o.departure_key for o in train_rows}),
            "coverage": {k: {"train_flights": len(coverage[k]), "test_flights": len(checked[k])}
                         for k in sorted(coverage.keys() | checked.keys())},
        }


def _eligible(train, test, candidate, extra=None, base=None):
    """Частые проверки одного рейса не дают права показывать прогноз всей группе."""
    results = {}
    cohort = []
    for key, rows, limits in _segments(train, test):
        score = _check_decisions(rows, candidate, extra, base)
        results[key] = {**limits, **score}
        cohort.extend(rows)
    check = _check_decisions(cohort, candidate, extra, base)
    passed = [item for item in results.values() if item["passed"]]
    return {**check, "passed": check["passed"] and bool(passed), "segments": results,
            "bands": sorted({b for item in passed for b in item["bands"]})}


def _check_decisions(rows, candidate, extra, base):
    flights = len({o.departure_key for o in rows})
    result = {"test_rows": len(rows), "test_flights": flights, "passed": False}
    if not rows:
        return result
    probs = candidate.probabilities(rows, extra)
    decisions = probs >= candidate.threshold
    model = compute_metrics(rows, decisions, probs)
    diag = summarize_decisions(rows, decisions, probs)
    buy = compute_metrics(rows, [0] * len(rows))
    wait = compute_metrics(rows, [1] * len(rows))
    rules = compute_metrics(rows, _rules(rows))
    baselines = {"baseline_always_buy": buy, "baseline_always_wait": wait, "baseline_rules": rules}
    if base is not None:
        baselines["base"] = base.evaluate(rows)
    result["metrics"] = {"model": model, **baselines}
    result["diagnostics"] = diag
    result["passed"] = (flights >= MIN_TEST_FLIGHTS and len({o.label for o in rows}) == 2
                        and diag["constant_strategy"] is None
                        and is_model_better(model, *baselines.values()) and model["brier"] < 0.25
                        and (base is None or model["brier"] <= baselines["base"]["brier"]))
    return result


def _check_outcomes(train, test, folds):
    model, summary = train_outcomes(train, test, folds)
    summary["segments"] = {}
    for key, rows, limits in _segments(train, test):
        scores = model.evaluate(rows)
        scores["passed"] = [name for name in scores["passed"] if name in model.passed]
        summary["segments"][key] = {**limits, **scores}
    summary["active"] = any(item["passed"] for item in summary["segments"].values())
    return summary, model if summary["active"] else None


def _evaluate(report, train, test, folds, directory, use_tp):
    # Выбор алгоритма и порогов полностью завершается до расчёта метрик на тесте.
    candidates = {name: train_candidate(name, train, folds) for name in ("logistic", "boosting")}
    name = min(candidates, key=lambda k: (candidates[k][1]["brier"], candidates[k][1]["risk_pct"]))
    base = candidates[name][0]
    metrics = {k: model.evaluate(test) for k, (model, _) in candidates.items()}
    base_probs = base.probabilities(test)
    base_decisions = base_probs >= base.threshold
    diag = summarize_decisions(test, base_decisions, base_probs)
    prior_brier = prior_baseline_brier(train, test)
    raw_prob_mean = None
    if test:
        raw_probs = base.model.predict_proba(_matrix(test, None))[:, 1]
        w_test = weights(test)
        raw_prob_mean = round(sum(float(p) * wt for p, wt in zip(raw_probs, w_test)) / sum(w_test), 4)
    buy = compute_metrics(test, [0] * len(test))
    wait = compute_metrics(test, [1] * len(test))
    rules = compute_metrics(test, _rules(test))
    score = metrics[name]
    eligible = _eligible(train, test, base)
    better = (eligible["passed"] and diag["constant_strategy"] is None
              and is_model_better(score, buy, wait, rules))
    report.update(
        algorithm=name, boosting_iterations=candidates["boosting"][0].model["clf"].n_iter_,
        threshold=base.threshold, lead_days=_leads(train), eligible=eligible,
        validation={k: m for k, (_, m) in candidates.items()},
        metrics={**metrics, "model": score, "baseline_always_buy": buy,
                 "baseline_always_wait": wait, "baseline_rules": rules},
        diagnostics={
            **diag,
            "train_unique_flights": len({o.departure_key for o in train}),
            "prior_brier": prior_brier,
            "raw_prob_mean": raw_prob_mean,
        },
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


def _key(horizon: int | None) -> str:
    return str(horizon) if horizon else "departure"


def _model_dir(directory: Path, horizon: int | None) -> Path:
    return directory if horizon == HORIZON_DAYS else directory / _key(horizon)


def _split_horizon(rows, today, horizon):
    if horizon is not None:
        # Неполную последнюю неделю нельзя проверять на более свежих данных,
        # чем остальные примеры. Иначе в конце теста останутся только близкие вылеты.
        return _forward_split([o for o in rows if (today - o.obs_date).days > horizon])

    # Для переменного окна подбираем срок по покрытию, не заглядывая в исходы.
    # Конец теста должен отстоять от сегодня хотя бы на максимальную длину
    # окна. Иначе дальние вылеты не попадут в проверку даже через год сбора.
    max_days = max(((o.window_end - o.obs_date).days for o in rows), default=0)
    train, test = [], []
    for days in sorted({7, 14, 30, 60, 90, 120, 150, 210, max_days}, reverse=True):
        if days > max_days:
            continue
        mature = [o for o in rows if (o.window_end - o.obs_date).days <= days < (today - o.obs_date).days]
        train, test = _forward_split(mature)
        if (len(train) >= MIN_TRAIN_ROWS and len(test) >= MIN_TEST_ROWS
                and len({o.departure_key for o in train}) >= MIN_TRAIN_ROUTES):
            return train, test
    return train, test


def train_and_eval(
    history: PriceHistory,
    forecast_dir: Path | str,
    today: date | None = None,
    *,
    use_tp: bool = False,
) -> dict[str, Any]:
    """Общая история, независимые обучение, калибровка и допуск каждого горизонта."""
    directory = Path(forecast_dir)
    directory.mkdir(parents=True, exist_ok=True)
    today = _normalize_date(today) or date.today()
    searches = _SearchHistory(history, today)
    run_id = uuid.uuid4().hex
    reports, artifacts = {}, {}
    for horizon in HORIZONS:
        reports[_key(horizon)], artifacts[horizon] = _train_horizon(searches, horizon, directory, use_tp)
    # Верхние поля недельного отчёта сохраняем для имеющихся читателей и CLI.
    report = {
        **reports["7"], "horizons": reports, "version": MODEL_VERSION, "run_id": run_id,
        "trained_at": datetime.now().isoformat(timespec="seconds"),
        "features": ["origin", "destination", *FEATURE_NAMES],
        "departed_flights_count": history.count_departed_flights(today),
    }
    # Не подменяем недельную модель, пока ещё учатся длинные горизонты.
    for horizon, (base, api, shadow, outcomes) in artifacts.items():
        folder = _model_dir(directory, horizon)
        folder.mkdir(exist_ok=True)
        _write_models(folder / "model.pkl", run_id, base, api, horizon=horizon)
        _write_models(folder / "shadow.pkl", run_id, shadow, horizon=horizon)
        _write_models(folder / "outcomes.pkl", run_id, outcomes, horizon=horizon)
    _save_report(report, directory)
    return report


def _train_horizon(searches, horizon, directory, use_tp):
    rows = searches.labelled(horizon)
    train, test = _split_horizon(rows, searches.today, horizon)
    all_folds = _folds(train, require_drop_classes=False)
    folds = [(a, b) for a, b in all_folds if len({o.label for o in a}) == 2]
    n_flights = len({o.departure_key for o in train})
    report = {
        "horizon_days": horizon, "samples_total": len(rows),
        "unconfirmed": len(searches.candidates) - len(rows),
        "train_rows": len(train), "test_rows": len(test),
        "excluded_from_split": len(rows) - len(train) - len(test),
        "train_routes": n_flights, "test_routes": len({o.departure_key for o in test}),
        "routes_count": len({(o.origin, o.destination) for o in rows}),
        "segments": dict(Counter(_segment(o.query) for o in rows)),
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
    base = api = outcomes = None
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
            report["lead_days"] = _leads(train)
            with threadpool_limits(limits=1):
                if len({o.label for o in train}) < 2:
                    report["verdict"] = "не лучше правил"
                elif len(folds) < 2 or len({o.label for _, block in folds for o in block}) < 2:
                    report["verdict"] = "рано: мало периодов с подтверждёнными исходами для калибровки"
                else:
                    base, api = _evaluate(report, train, test, folds, directory, use_tp)
                # Ожидаемые цены и риск роста имеют собственные цели и допуск.
                report["outcomes"], outcomes = _check_outcomes(train, test, all_folds)
    accepted = report["verdict"] == "лучше правил"
    report["shadow_only"] = base is not None and not accepted
    return report, (base if accepted else None, api, base if report["shadow_only"] else None, outcomes)


@dataclass(frozen=True)
class PriceForecast:
    days: int
    drop_prob: float | None
    outcomes: dict[str, int | float]


def _allowed(section, segment, lead):
    limits = section.get("segments", {}).get(segment)
    if not limits or _lead_band(lead) not in limits["bands"]:
        return None
    low, high = limits["lead_days"]
    return limits["passed"] if low <= lead <= high else None


def _read_model(path, run_id, horizon):
    try:
        with path.open("rb") as f:
            model = pickle.load(f)
        if (model.get("version") == MODEL_VERSION and model["run_id"] == run_id
                and model["file"] == path.name and model["horizon_days"] == horizon):
            return model
    except FileNotFoundError:
        pass
    except (OSError, EOFError, pickle.UnpicklingError, ImportError, AttributeError, KeyError, TypeError, ValueError) as exc:
        log.warning("Модель недоступна (%s)", type(exc).__name__)
    return None


def _tp_extra(directory, obs, now):
    try:
        with ObservationArchive.reader(directory) as db:
            data = read_features(db, obs.query, obs.as_of, valid_at=now)
        if data:
            return {id(obs): _api_vector(data, obs.min_price)}
    except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, RuntimeError, IndexError):
        log.warning("Признаки API недоступны, использую обычный прогноз")
    return None


def _predict_horizon(directory, horizon, run_id, checks, obs, extra):
    base_ok, api_ok, shadow_only, allowed = checks
    folder = _model_dir(directory, horizon)
    prob, outcomes = None, {}
    if api_ok or base_ok:
        model = _read_model(folder / "model.pkl", run_id, horizon)
        if model and api_ok and extra and model["tp"] is not None:
            prob = float(model["tp"].probabilities([obs], extra)[0])
        if prob is None and model and base_ok and model["base"] is not None:
            prob = float(model["base"].probabilities([obs])[0])
    if prob is None and shadow_only:
        model = _read_model(folder / "shadow.pkl", run_id, horizon)
        if model:
            prob = float(model["base"].probabilities([obs])[0])
    if allowed:
        model = _read_model(folder / "outcomes.pkl", run_id, horizon)
        if model:
            outcomes = model["base"].predict(obs, allowed=allowed)
    return prob, outcomes


def _consistent(points: list[PriceForecast], price: int) -> list[PriceForecast]:
    """Не публикуем противоречивые оценки вложенных окон и не правим вероятности вручную."""
    # Когда канун вылета совпадает с концом фиксированного окна, сохраняем
    # его оценки и дополняем их проверенными показателями второй модели.
    by_day = {}
    for point in points:
        prior = by_day.get(point.days)
        if prior is not None:
            point = PriceForecast(point.days, prior.drop_prob if prior.drop_prob is not None else point.drop_prob,
                                  {**point.outcomes, **prior.outcomes})
        by_day[point.days] = point
    result = []
    previous_min = {}
    previous_drop = 0.0
    discount = price * (1 - PRICE_DROP_THRESHOLD)
    for point in sorted(by_day.values(), key=lambda x: x.days):
        prob = point.drop_prob
        if prob is not None and previous_drop <= prob <= 1:
            previous_drop = prob
        else:
            prob = None
        values = {}
        for key, value in point.outcomes.items():
            if key in QUANTILES:
                # Если вероятность скидки выше 50%, медиана минимума не может
                # быть выше цены со скидкой. Учитываем округление до рубля.
                level = QUANTILES[key]
                if previous_drop >= level and value > discount + 0.5:
                    continue
                if prob is not None and prob < level and value < discount - 0.5:
                    continue
            if key == "min_p25_rub" and value > min(point.outcomes.get("min_p50_rub", float("inf")),
                                                    previous_min.get("min_p50_rub", float("inf"))):
                continue
            if key == "rise_pct" and value < RISE_THRESHOLD_PCT * point.outcomes.get("rise_prob", 0):
                continue
            if key in MINIMUMS:
                if value > previous_min.get(key, float("inf")):
                    continue
                previous_min[key] = value
            values[key] = value
        if prob is not None or values:
            result.append(PriceForecast(point.days, prob, values))
    return result


def predict_prices(
    history: PriceHistory,
    q: Query,
    stats: dict | None = None,
    forecast_dir: Path | str | None = None,
    now: float | None = None,
    *,
    use_tp: bool = False,
    shadow: bool = False,
    horizons: tuple[int | None, ...] = HORIZONS,
) -> list[PriceForecast]:
    """Один срез цен для всех сроков. Каждую оценку допускаем отдельно."""
    now = time.time() if now is None else float(now)
    today = datetime.fromtimestamp(now).date()
    if not forecast_dir or not supported(q):
        return []
    lead = (q.depart - today).days
    directory = Path(forecast_dir)
    report = load_report(directory)
    if not report or report.get("version") != MODEL_VERSION:
        return []
    try:
        import sklearn
        from threadpoolctl import threadpool_limits

        plans = []
        segment = _segment(q)
        for horizon in HORIZONS:
            days = _duration(lead, horizon)
            if horizon not in horizons or days is None:
                continue
            entry = report["horizons"].get(_key(horizon), {})
            if entry.get("sklearn") != sklearn.__version__ or entry["horizon_days"] != horizon:
                continue
            api = entry.get("api") or {}
            base_ok = entry["verdict"] == "лучше правил" and _allowed(entry["eligible"], segment, lead)
            api_ok = (use_tp and tp_recent.supported(q) and api.get("active")
                      and _allowed(api["eligible"], segment, lead))
            low, high = entry["lead_days"]
            shadow_only = shadow and entry.get("shadow_only") and low <= lead <= high
            amounts = entry.get("outcomes") or {}
            allowed = amounts.get("active") and _allowed(amounts, segment, lead)
            if base_ok or api_ok or shadow_only or allowed:
                plans.append((horizon, days, (base_ok, api_ok, shadow_only, allowed)))
        if not plans:
            return []

        rows = _searches(history, since=today - timedelta(days=LOOKBACK_DAYS), until=now)
        relevant = [o for o in rows if o.obs_date == today and o.query == q]
        if not relevant:
            return []
        obs = _cheapest(relevant)[-1]
        recent = {o.search_id for o in rows if o.flight_key == obs.flight_key and o.search_id
                  and obs.observed_at - 30 * 86400 <= o.observed_at <= obs.observed_at}
        if len(recent) < MIN_RECENT_SEARCHES:
            return []
        if stats is not None and (stats.get("last_price") != obs.min_price
                                  or stats.get("observed_at", obs.observed_at) != obs.observed_at):
            return []
        enrich(rows, target=obs)
        extra = _tp_extra(directory, obs, now) if any(checks[1] for _, _, checks in plans) else None
        points = []
        with threadpool_limits(limits=1):
            for horizon, days, checks in plans:
                try:
                    prob, amounts = _predict_horizon(directory, horizon, report["run_id"], checks, obs, extra)
                    points.append(PriceForecast(days, prob, amounts))
                except Exception as exc:  # noqa: BLE001 — сохраняем результаты остальных горизонтов.
                    log.warning("Прогноз %s недоступен (%s)", _key(horizon), type(exc).__name__)
        return _consistent(points, obs.min_price)
    except ImportError:
        return []
    except Exception:
        log.exception("Ошибка прогноза по истории цен")
        return []


def predict_drop_prob(
    history: PriceHistory,
    q: Query,
    stats: dict | None = None,
    forecast_dir: Path | str | None = None,
    now: float | None = None,
    *,
    use_tp: bool = False,
    shadow: bool = False,
    horizon_days: int | None = HORIZON_DAYS,
) -> float | None:
    """Вероятность скидки на один срок. По умолчанию сохраняется недельный прогноз."""
    points = predict_prices(history, q, stats, forecast_dir, now, use_tp=use_tp, shadow=shadow,
                            horizons=(horizon_days,))
    return points[0].drop_prob if points else None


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


def _write_models(path: Path, run_id: str, base, api=None, *, horizon: int | None) -> None:
    if base is not None or api is not None:
        bundle = {"version": MODEL_VERSION, "run_id": run_id, "file": path.name,
                  "horizon_days": horizon, "base": base, "tp": api}
        _atomic_write(path, pickle.dumps(bundle))
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Не удалось удалить предыдущую модель")
