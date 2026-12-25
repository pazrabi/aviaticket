"""Ядро прогноза v2 (Фаза 2 мастер-плана).

Исправляет ключевые дефекты v1:
- Нормировка весов к числу уникальных вылетов N_flights (вместо len(rows)).
- Компактный вектор из 33 доменных признаков с нативным NaN вместо сентинела -1.0.
- Empirical Bayes кодирование маршрута вместо 96 airport OneHot-колонок.
- Единая сложность деревьев (clipped median по фолдам) без коллапса в 5 деревьев.
- 3-слойное разделение train / calibration / threshold по времени и вылетам.
- PriorShiftCalibrator (устойчивая коррекция базовой частоты без пережатия Platt).
- Вариант Б: прямой прогноз разницы потерь E[regret(wait) - regret(buy)]
  с зоной воздержания (3-статусный вердикт: buy / wait / hold).
- Pareto-таблица (покрытие vs точность) и парный cluster-bootstrap 95% CI.
"""
from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from . import advice
from .forecast_features import Observation, dedupe_daily

NAN = float("nan")

FEATURE_NAMES_V2: tuple[str, ...] = (
    # Контекст срока и поездки (8)
    "days_to_departure",
    "log_days_to_departure",
    "depart_weekday",
    "obs_weekday",
    "is_weekend_depart",
    "is_round_trip",
    "trip_duration_days",
    "adults",
    # Тариф и багаж (2)
    "baggage_with",
    "baggage_without",
    # Позиция и динамика ряда (10)
    "price_rel_median",
    "price_rel_min",
    "price_rel_max",
    "spread_p25_median",
    "percentile_of_last",
    "volatility_pct",
    "trend_3d",
    "trend_7d",
    "days_since_min",
    "price_rel_direction",
    # Кривая и дефицит инвентаря (6)
    "curve_ratio",
    "curve_closer_rel",
    "second_gap_pct",
    "third_gap_pct",
    "p50_gap_pct",
    "direct_gap_pct",
    # Качество предложения (6)
    "offer_count",
    "carrier_count",
    "cheapest_is_direct",
    "cheapest_depart_hour",
    "cross_site_outlier_pct",
    "is_lcc",
    # Сглаженный априор маршрута (1)
    "route_eb_prior",
)

LCC_CARRIERS: frozenset[str] = frozenset({
    "DP", "5N", "W6", "W4", "W9", "PC", "VF", "FR", "U2", "G9", "FZ", "ПОБЕДА", "SMARTAVIA",
})

# Направления монотонности для бустинга (1: рост -> выше шанс скидки/ниже риск покупки,
# -1: рост -> ниже шанс скидки, 0: свободно). Используется при обучении sklearn HGB.
MONOTONIC_DROP_CONSTRAINTS_V2: tuple[int, ...] = tuple(
    {
        "days_to_departure": 1,
        "log_days_to_departure": 1,
        "price_rel_median": 1,
        "price_rel_min": 1,
        "second_gap_pct": 1,
        "third_gap_pct": 1,
        "route_eb_prior": 1,
    }.get(name, 0)
    for name in FEATURE_NAMES_V2
)


def flight_weights(rows: Sequence[Observation]) -> list[float]:
    """Веса с суммой N_flights (каждый уникальный вылет имеет суммарный вес 1.0)."""
    counts = Counter(o.departure_key for o in rows)
    return [1.0 / counts[o.departure_key] for o in rows]


def effective_sample_size(sample_w: Sequence[float]) -> float:
    """Эффективный размер выборки Киша (Kish ESS)."""
    s1 = sum(sample_w)
    s2 = sum(w * w for w in sample_w)
    return (s1 * s1 / s2) if s2 > 0 else 0.0


def _opt_float(val: Any) -> float:
    if val is None:
        return NAN
    f = float(val)
    return f if math.isfinite(f) else NAN


def _cross_site_outlier_pct(obs: Observation) -> float:
    """Разрыв (%) между самым дешёвым сайтом и медианой остальных сайтов."""
    if not obs.site_min_prices or len(obs.site_min_prices) < 2:
        return NAN
    prices = sorted(int(v) for v in obs.site_min_prices.values() if v and v > 0)
    if len(prices) < 2:
        return NAN
    best = prices[0]
    rest = prices[1:]
    mid = len(rest) // 2
    med = rest[mid] if len(rest) % 2 == 1 else (rest[mid - 1] + rest[mid]) / 2.0
    return 100.0 * (med - best) / best


def _is_lcc_flag(airline: str | None) -> float:
    if not airline:
        return NAN
    code = airline.strip().upper()
    return 1.0 if code in LCC_CARRIERS else 0.0


def _pct_gap(other: int | None, price: int) -> float:
    if other is None or price <= 0 or other <= 0:
        return NAN
    return 100.0 * (other - price) / price


def _curve_pair(curve: dict | None, days: int) -> tuple[float, float]:
    if not curve:
        return NAN, NAN
    current = advice._bucket_for_days(days)
    ratio = (curve.get(current) or {}).get("ratio") if current else None
    if not ratio or ratio <= 0:
        return NAN, NAN
    closer = None
    for name, _, _ in advice.CURVE_BUCKETS:
        if name == current:
            break
        item = curve.get(name)
        if item and item.get("ratio"):
            closer = float(item["ratio"])
    return float(ratio), (closer / float(ratio) if closer is not None else NAN)


@dataclass
class EmpiricalBayesRouteEncoder:
    """Out-of-fold / fit-only сглаженный приор маршрута (замена 96 airport OneHot)."""

    smoothing: float = 10.0
    global_prior: float = 0.5
    route_stats: dict[tuple[str, str], tuple[float, float]] | None = None
    origin_stats: dict[str, tuple[float, float]] | None = None

    def fit(self, rows: Sequence[Observation], targets: Sequence[float]) -> "EmpiricalBayesRouteEncoder":
        if not rows:
            self.route_stats = {}
            self.origin_stats = {}
            return self
        w = flight_weights(rows)
        total_w = sum(w)
        self.global_prior = sum(wi * ti for wi, ti in zip(w, targets)) / total_w if total_w > 0 else 0.5
        by_route: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
        by_origin: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for o, wi, ti in zip(rows, w, targets):
            r = by_route[(o.origin, o.destination)]
            r[0] += wi * ti
            r[1] += wi
            org = by_origin[o.origin]
            org[0] += wi * ti
            org[1] += wi
        self.route_stats = {k: (v[0], v[1]) for k, v in by_route.items()}
        self.origin_stats = {k: (v[0], v[1]) for k, v in by_origin.items()}
        return self

    def transform_one(self, obs: Observation) -> float:
        base = self.global_prior
        if self.origin_stats and obs.origin in self.origin_stats:
            num, den = self.origin_stats[obs.origin]
            base = (num + self.smoothing * self.global_prior) / (den + self.smoothing)
        if self.route_stats and (obs.origin, obs.destination) in self.route_stats:
            num, den = self.route_stats[(obs.origin, obs.destination)]
            return (num + self.smoothing * base) / (den + self.smoothing)
        return base


def extract_features_v2(
    obs: Observation,
    *,
    route_encoder: EmpiricalBayesRouteEncoder | None = None,
) -> list[float]:
    """Компактный вектор доменных признаков v2 с нативным NaN вместо -1.0."""
    stats = obs.stats or {}
    price = obs.min_price
    days = (obs.depart - obs.obs_date).days
    center = stats.get("median")
    p25 = stats.get("p25")
    direction = stats.get("direction_median")
    curve_ratio, curve_closer_rel = _curve_pair(obs.curve, days)

    is_direct = NAN
    if obs.cheapest_transfers is not None:
        is_direct = 1.0 if obs.cheapest_transfers == 0 else 0.0

    trip_days = float((obs.return_date - obs.depart).days) if obs.return_date else 0.0
    route_prior = route_encoder.transform_one(obs) if route_encoder is not None else NAN

    return [
        float(days),
        math.log1p(max(0, days)),
        float(obs.depart.weekday()),
        float(obs.obs_date.weekday()),
        1.0 if obs.depart.weekday() >= 5 else 0.0,
        1.0 if obs.return_date is not None else 0.0,
        trip_days,
        float(obs.adults),
        1.0 if obs.baggage == "with" else 0.0,
        1.0 if obs.baggage == "without" else 0.0,
        (price / float(center)) if center else NAN,
        (price / float(stats["min"])) if stats.get("min") else NAN,
        (price / float(stats["max"])) if stats.get("max") else NAN,
        (float(p25) / float(center)) if (p25 is not None and center) else NAN,
        _opt_float(stats.get("percentile_of_last")),
        _opt_float(stats.get("volatility_pct")),
        _opt_float(stats.get("trend_3d_pct")),
        _opt_float(stats.get("trend_7d_pct")),
        _opt_float(stats.get("days_since_min")),
        (price / obs.adults / float(direction)) if (direction and obs.adults > 0) else NAN,
        curve_ratio,
        curve_closer_rel,
        _pct_gap(obs.second_price, price),
        _pct_gap(obs.third_price, price),
        _pct_gap(obs.p50_offer_price, price),
        _pct_gap(obs.direct_min_price, price),
        float(obs.offers) if obs.offers else NAN,
        _opt_float(obs.carrier_count),
        is_direct,
        _opt_float(obs.cheapest_depart_hour),
        _cross_site_outlier_pct(obs),
        _is_lcc_flag(obs.cheapest_airline),
        route_prior,
    ]


def choose_boosting_iterations(
    fold_best_iters: Sequence[int],
    *,
    min_iter: int = 15,
    max_iter: int = 120,
    default_iter: int = 35,
) -> int:
    """Единое стабильное число деревьев для финальной модели без коллапса в 5."""
    valid = sorted(int(n) for n in fold_best_iters if n and n > 0)
    if not valid:
        return default_iter
    mid = valid[len(valid) // 2] if len(valid) % 2 == 1 else (valid[len(valid) // 2 - 1] + valid[len(valid) // 2]) // 2
    return max(min_iter, min(max_iter, mid))


def _logit(p: float) -> float:
    clipped = min(max(p, 1e-6), 1.0 - 1e-6)
    return math.log(clipped / (1.0 - clipped))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 700.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -700.0))
    return z / (1.0 + z)


@dataclass
class PriorShiftCalibrator:
    """Сдвиг логита под актуальную взвешенную частоту скидок (устойчивее Platt)."""

    shift: float = 0.0
    shrinkage: float = 0.5  # 0 = не двигаем, 1 = полный сдвиг к новой базе

    def fit(self, probs: Sequence[float], labels: Sequence[int], sample_w: Sequence[float] | None = None) -> "PriorShiftCalibrator":
        if not probs or not labels:
            self.shift = 0.0
            return self
        w = list(sample_w) if sample_w is not None else [1.0] * len(probs)
        total = sum(w)
        if total <= 0:
            self.shift = 0.0
            return self
        pred_mean = sum(wi * pi for wi, pi in zip(w, probs)) / total
        true_mean = sum(wi * yi for wi, yi in zip(w, labels)) / total
        raw_shift = _logit(true_mean) - _logit(pred_mean)
        self.shift = max(-2.0, min(2.0, self.shrinkage * raw_shift))
        return self

    def transform(self, probs: Sequence[float]) -> list[float]:
        return [_sigmoid(_logit(p) + self.shift) for p in probs]


def weighted_brier(probs: Sequence[float], labels: Sequence[int], sample_w: Sequence[float]) -> float:
    total = sum(sample_w)
    if total <= 0:
        return NAN
    return sum(w * (p - y) ** 2 for p, y, w in zip(probs, labels, sample_w)) / total


def regret_costs(obs: Observation, *, penalty: float = 2.0) -> tuple[float, float]:
    """(cost_buy, cost_wait) в % исходной цены с асимметричным штрафом за переплату."""
    best = min(obs.min_price, obs.subsequent_min)
    buy = 100.0 * (obs.min_price - best) / obs.min_price
    wait_raw = 100.0 * (obs.purchase_price - best) / obs.min_price
    extra = max(penalty - 1.0, 0.0) * max(wait_raw - buy, 0.0)
    return buy, wait_raw + extra


def regret_delta(obs: Observation, *, penalty: float = 2.0) -> float:
    """Цель Варианта Б: < 0 означает ожидание выгоднее покупки сейчас."""
    buy, wait = regret_costs(obs, penalty=penalty)
    return wait - buy


@dataclass
class RegretDecisionPolicy:
    """3-статусный вердикт по прогнозу ожидаемой разницы потерь (wait - buy)."""

    abstain_buy: float = 0.5   # >= abstain_buy -> "buy"
    abstain_wait: float = 0.5  # <= -abstain_wait -> "wait"

    def decide(self, pred_delta: float) -> str:
        if pred_delta <= -self.abstain_wait:
            return "wait"
        if pred_delta >= self.abstain_buy:
            return "buy"
        return "hold"

    def decide_batch(self, pred_deltas: Sequence[float]) -> list[str]:
        return [self.decide(d) for d in pred_deltas]


def fit_regret_abstain_band(
    rows: Sequence[Observation],
    pred_deltas: Sequence[float],
    *,
    penalty: float = 2.0,
    min_coverage: float = 0.25,
    hold_actions: Sequence[int] | None = None,
) -> RegretDecisionPolicy:
    """Подбирает симметричную зону воздержания только на выделенном thresh-окне."""
    if not rows or len(rows) != len(pred_deltas):
        return RegretDecisionPolicy()
    w = flight_weights(rows)
    total_w = sum(w)
    costs = [regret_costs(o, penalty=penalty) for o in rows]
    fallback = list(hold_actions) if hold_actions is not None else [0] * len(rows)
    candidates = [0.0, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0]
    best_score = (float("inf"), float("inf"))
    best_band = 0.5
    for band in candidates:
        policy = RegretDecisionPolicy(abstain_buy=band, abstain_wait=band)
        strong_w = 0.0
        risk_sum = 0.0
        for d, (buy, wait), fb, wi in zip(pred_deltas, costs, fallback, w):
            verdict = policy.decide(d)
            if verdict == "wait":
                strong_w += wi
                risk_sum += wi * wait
            elif verdict == "buy":
                strong_w += wi
                risk_sum += wi * buy
            else:
                risk_sum += wi * (wait if fb else buy)
        cov = strong_w / total_w if total_w > 0 else 0.0
        if cov < min_coverage and band > 0:
            continue
        score = (risk_sum / total_w if total_w > 0 else float("inf"), -cov)
        if score < best_score:
            best_score = score
            best_band = band
    return RegretDecisionPolicy(abstain_buy=best_band, abstain_wait=best_band)


def split_train_cal_thresh(
    rows: Sequence[Observation],
    *,
    cal_frac: float = 0.2,
    thresh_frac: float = 0.2,
) -> tuple[list[Observation], list[Observation], list[Observation]]:
    """Строгое непересекающееся 3-слойное разделение внутри обучения (train -> cal -> thresh)."""
    days = sorted({o.obs_date for o in rows})
    if len(days) < 5:
        return list(rows), [], []
    n_days = len(days)
    cal_start = days[max(1, int(n_days * (1.0 - cal_frac - thresh_frac)))]
    thresh_start = days[max(2, int(n_days * (1.0 - thresh_frac)))]
    if thresh_start <= cal_start:
        return list(rows), [], []

    thresh = [o for o in rows if o.obs_date >= thresh_start]
    thresh_flights = {o.departure_key for o in thresh}
    cal = [
        o for o in rows
        if cal_start <= o.obs_date < thresh_start
        and o.window_end is not None and o.window_end < thresh_start
        and o.departure_key not in thresh_flights
    ]
    held = thresh_flights | {o.departure_key for o in cal}
    train = [
        o for o in rows
        if o.obs_date < cal_start
        and o.window_end is not None and o.window_end < cal_start
        and o.departure_key not in held
    ]
    return train, cal, thresh


def cluster_bootstrap_ci(
    rows: Sequence[Observation],
    values: Sequence[float],
    *,
    n_resamples: int = 2000,
    seed: int = 42,
) -> tuple[float, float, float]:
    """Среднее по вылетам и 95% доверительный интервал (парный cluster-bootstrap)."""
    if not rows or len(rows) != len(values):
        return NAN, NAN, NAN
    groups: dict[tuple, list[float]] = defaultdict(list)
    for o, v in zip(rows, values):
        groups[o.departure_key].append(float(v))
    flight_means = [sum(vs) / len(vs) for vs in groups.values()]
    n = len(flight_means)
    point = sum(flight_means) / n
    if n < 2:
        return point, point, point
    rng = random.Random(seed)
    boot = sorted(
        sum(flight_means[rng.randrange(n)] for _ in range(n)) / n
        for _ in range(n_resamples)
    )
    lo = boot[max(0, int(0.025 * (n_resamples - 1)))]
    hi = boot[min(n_resamples - 1, int(0.975 * (n_resamples - 1)))]
    return round(point, 4), round(lo, 4), round(hi, 4)


def selective_pareto(
    rows: Sequence[Observation],
    pred_deltas: Sequence[float],
    *,
    coverages: Sequence[float] = (0.10, 0.25, 0.50, 0.75, 1.00),
    n_resamples: int = 1000,
) -> list[dict[str, Any]]:
    """Кривая покрытие vs точность для Варианта Б (отдельно buy и wait, с 95% CI)."""
    if not rows or len(rows) != len(pred_deltas):
        return []
    mags = sorted((abs(d), i) for i, d in enumerate(pred_deltas))
    n = len(rows)
    w = flight_weights(rows)
    report: list[dict[str, Any]] = []
    for target_cov in coverages:
        k = max(1, int(round(target_cov * n)))
        selected = [i for _, i in mags[n - k:]]
        sel_rows = [rows[i] for i in selected]
        sel_w = [w[i] for i in selected]
        buy_correct, buy_w = 0.0, 0.0
        wait_correct, wait_w = 0.0, 0.0
        correct_flags: list[float] = []
        for i, wi in zip(selected, sel_w):
            is_wait = pred_deltas[i] < 0
            label = rows[i].label
            hit = 1.0 if (is_wait and label == 1) or (not is_wait and label == 0) else 0.0
            correct_flags.append(hit)
            if is_wait:
                wait_w += wi
                wait_correct += wi * hit
            else:
                buy_w += wi
                buy_correct += wi * hit
        acc, ci_lo, ci_hi = cluster_bootstrap_ci(sel_rows, correct_flags, n_resamples=n_resamples)
        report.append({
            "target_coverage": target_cov,
            "actual_coverage": round(k / n, 4),
            "rows": k,
            "unique_flights": len({o.departure_key for o in sel_rows}),
            "accuracy": acc,
            "ci95": [ci_lo, ci_hi],
            "buy_precision": round(buy_correct / buy_w, 4) if buy_w > 0 else None,
            "wait_precision": round(wait_correct / wait_w, 4) if wait_w > 0 else None,
        })
    return report


def prepare_daily_panel(rows: Sequence[Observation], *, mode: str = "first") -> list[Observation]:
    """Возвращает очищенную дневную панель: 1 строка на (flight_key, baggage, obs_date)."""
    return dedupe_daily(list(rows), mode=mode)


def _active_feature_indices(X) -> list[int]:
    """Индексы колонок с >=2 уникальными конечными значениями (обход бага sklearn 1.9.1)."""
    import numpy as np

    cols: list[int] = []
    for j in range(X.shape[1]):
        col = X[:, j]
        finite = col[np.isfinite(col)]
        if finite.size >= 2 and np.unique(finite).size >= 2:
            cols.append(j)
    return cols


def _estimate_best_iter_hgb(estimator_cls, kwargs: dict[str, Any], X_tr, y_tr, w_tr, X_val, y_val, w_val) -> int:
    """Оценивает оптимальное число деревьев по val-окну с безопасным зажимом [15, 120]."""
    import numpy as np

    if X_val is None or len(y_val) < 10:
        return choose_boosting_iterations([], default_iter=35)
    try:
        trial = estimator_cls(
            **kwargs, max_iter=120, early_stopping=True, n_iter_no_change=12, tol=1e-6,
        )
        trial.fit(X_tr, y_tr, sample_weight=w_tr, X_val=X_val, y_val=y_val, sample_weight_val=w_val)
        scores = getattr(trial, "validation_score_", None)
        if scores is not None and len(scores) > 1:
            best = int(np.argmax(scores[1:])) + 1
            return choose_boosting_iterations([best], min_iter=15, max_iter=120)
    except TypeError:
        pass
    return choose_boosting_iterations([], default_iter=35)


def train_v2_variant_a(
    train_rows: Sequence[Observation],
    *,
    penalty: float = 2.0,
    shrinkage: float = 0.5,
) -> dict[str, Any]:
    """Обучает Вариант А v2: P(drop>=5%) + EB-приоры + monotonic + PriorShiftCalibrator."""
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingClassifier

    panel = prepare_daily_panel(train_rows, mode="first")
    tr, cal, th = split_train_cal_thresh(panel)
    if len(tr) < 50 or len({o.label for o in tr}) < 2:
        raise ValueError("Недостаточно данных обоих классов после 3-слойного разделения")

    y_tr = np.asarray([int(o.label) for o in tr], dtype=int)
    encoder = EmpiricalBayesRouteEncoder(smoothing=10.0).fit(tr, y_tr.tolist())
    X_tr_full = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in tr], dtype=float)
    active_cols = _active_feature_indices(X_tr_full)
    X_tr = X_tr_full[:, active_cols]
    w_tr = np.asarray(flight_weights(tr), dtype=float)

    kwargs = {
        "random_state": 42,
        "max_depth": 3,
        "max_leaf_nodes": 8,
        "min_samples_leaf": 10,
        "learning_rate": 0.05,
        "l2_regularization": 10.0,
        "monotonic_cst": [MONOTONIC_DROP_CONSTRAINTS_V2[j] for j in active_cols],
    }
    X_cal = y_cal = w_cal = None
    if cal and len({o.label for o in cal}) == 2:
        X_cal = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in cal], dtype=float)[:, active_cols]
        y_cal = np.asarray([int(o.label) for o in cal], dtype=int)
        w_cal = np.asarray(flight_weights(cal), dtype=float)

    n_iter = _estimate_best_iter_hgb(HistGradientBoostingClassifier, kwargs, X_tr, y_tr, w_tr, X_cal, y_cal, w_cal)
    model = HistGradientBoostingClassifier(**kwargs, max_iter=n_iter, early_stopping=False)
    model.fit(X_tr, y_tr, sample_weight=w_tr)

    calibrator = PriorShiftCalibrator(shrinkage=shrinkage)
    if X_cal is not None:
        raw_cal = model.predict_proba(X_cal)[:, 1].tolist()
        calibrator.fit(raw_cal, y_cal.tolist(), w_cal.tolist())

    threshold = 0.5
    thresh_rows = th if th else cal
    if thresh_rows:
        X_th = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in thresh_rows], dtype=float)[:, active_cols]
        probs_th = calibrator.transform(model.predict_proba(X_th)[:, 1].tolist())
        costs = [regret_costs(o, penalty=penalty) for o in thresh_rows]
        w_th = flight_weights(thresh_rows)
        best = (float("inf"), -0.5)
        for step in range(10, 96, 5):
            t = step / 100.0
            risk = sum(wi * (wait if p >= t else buy) for p, (buy, wait), wi in zip(probs_th, costs, w_th)) / sum(w_th)
            if (risk, -t) < best:
                best = (risk, -t)
                threshold = t

    return {
        "model": model,
        "route_encoder": encoder,
        "calibrator": calibrator,
        "active_cols": active_cols,
        "threshold": threshold,
        "n_iter": n_iter,
        "penalty": penalty,
    }


def train_v2_variant_b(
    train_rows: Sequence[Observation],
    *,
    penalty: float = 2.0,
    min_coverage: float = 0.25,
    kind: str = "boosting",
) -> dict[str, Any]:
    """Обучает Вариант Б (ожидаемая разница потерь) при наличии scikit-learn."""
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingRegressor
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import HuberRegressor
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    panel = prepare_daily_panel(train_rows, mode="first")
    tr, cal, th = split_train_cal_thresh(panel)
    if len(tr) < 50:
        raise ValueError("Недостаточно данных после 3-слойного разделения")

    y_tr = [regret_delta(o, penalty=penalty) for o in tr]
    encoder = EmpiricalBayesRouteEncoder(smoothing=10.0).fit(tr, y_tr)
    X_tr_full = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in tr], dtype=float)
    active_cols = _active_feature_indices(X_tr_full)
    X_tr = X_tr_full[:, active_cols]
    w_tr = np.asarray(flight_weights(tr), dtype=float)

    n_iter = None
    if kind == "linear":
        model = Pipeline([
            ("imputer", SimpleImputer(strategy="median", add_indicator=True)),
            ("scaler", StandardScaler()),
            ("reg", HuberRegressor(alpha=5.0, max_iter=500)),
        ])
        model.fit(X_tr, np.asarray(y_tr, dtype=float), reg__sample_weight=w_tr)
    else:
        kwargs = {
            "random_state": 42,
            "max_depth": 3,
            "max_leaf_nodes": 8,
            "min_samples_leaf": 10,
            "learning_rate": 0.05,
            "l2_regularization": 10.0,
            # Знак монотонности для regret_delta = wait - buy противоположен P(drop).
            "monotonic_cst": [-MONOTONIC_DROP_CONSTRAINTS_V2[j] for j in active_cols],
        }
        X_cal = y_cal = w_cal = None
        if cal:
            X_cal = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in cal], dtype=float)[:, active_cols]
            y_cal = np.asarray([regret_delta(o, penalty=penalty) for o in cal], dtype=float)
            w_cal = np.asarray(flight_weights(cal), dtype=float)
        n_iter = _estimate_best_iter_hgb(
            HistGradientBoostingRegressor, kwargs, X_tr, np.asarray(y_tr, dtype=float), w_tr, X_cal, y_cal, w_cal,
        )
        model = HistGradientBoostingRegressor(**kwargs, max_iter=n_iter, early_stopping=False)
        model.fit(X_tr, np.asarray(y_tr, dtype=float), sample_weight=w_tr)

    thresh_rows = th if th else cal
    if thresh_rows:
        X_th = np.asarray([extract_features_v2(o, route_encoder=encoder) for o in thresh_rows], dtype=float)[:, active_cols]
        preds = model.predict(X_th).tolist()
        policy = fit_regret_abstain_band(thresh_rows, preds, penalty=penalty, min_coverage=min_coverage)
    else:
        policy = RegretDecisionPolicy()

    return {
        "model": model,
        "route_encoder": encoder,
        "active_cols": active_cols,
        "policy": policy,
        "penalty": penalty,
        "kind": kind,
        "n_iter": n_iter,
    }
