"""Одинаковые срезы цен для обучения и прогноза по последнему реальному поиску."""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from itertools import groupby
from math import sqrt
from operator import attrgetter
from statistics import median

from . import advice
from .forecast_calendar import CALENDAR_FEATURE_NAMES, calendar_features
from .history import PriceHistory
from .models import Query

LOOKBACK_DAYS = 90
MIN_CURVE_SAMPLES = 30

FEATURE_NAMES = [
    "days_to_departure", "depart_weekday", "obs_weekday", "depart_month", "obs_month",
    "is_weekend_depart", "is_weekend_obs", "price_rel_median", "trend_3d", "trend_7d",
    "spread_p25_median", "samples", "trip_duration_days", "is_round_trip",
    "trend_3d_known", "trend_7d_known", "percentile_of_last", "volatility_pct",
    "price_rel_min", "price_rel_max", "days_since_min", "price_rel_direction",
    "curve_ratio", "curve_closer_rel", "site_count", "site_coverage", "offer_count",
    "second_gap_pct", "third_gap_pct", "adults", "baggage_with", "baggage_without",
    "new_year_period", "may_period", *CALENDAR_FEATURE_NAMES,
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
    label: int | None = None
    subsequent_min: int | None = None
    subsequent_last: int | None = None
    observed_at: float | None = None
    baggage: str = ""
    sites: str = ""
    second_price: int | None = None
    offers: int = 1
    search_id: str = ""
    recent_searches: int = 0
    window_end: date | None = None
    purchase_price: int | None = None
    stats: dict | None = None
    curve: dict | None = None
    third_price: int | None = None
    site_min_prices: dict[str, int] | None = None
    cheapest_site: str | None = None
    cheapest_airline: str | None = None
    cheapest_flight_no: str | None = None
    cheapest_depart_hour: int | None = None
    cheapest_transfers: int | None = None
    cheapest_duration_min: int | None = None
    carrier_count: int | None = None
    p50_offer_price: int | None = None
    direct_min_price: int | None = None

    @property
    def departure_key(self) -> tuple[str, str, date]:
        """Один вылет целиком остаётся в одной части временного разбиения."""
        return self.origin, self.destination, self.depart

    @property
    def flight_key(self) -> tuple[str, str, str, str, int]:
        ret_str = self.return_date.isoformat() if self.return_date else ""
        return (self.origin, self.destination, self.depart.isoformat(), ret_str, self.adults)

    @property
    def as_of(self) -> datetime:
        if self.observed_at is not None:
            return datetime.fromtimestamp(self.observed_at, timezone.utc)
        return datetime.combine(self.obs_date, dt_time.max).astimezone(timezone.utc)

    @property
    def query(self) -> Query:
        return Query(self.origin, self.destination, self.depart, adults=self.adults, return_date=self.return_date)

    @property
    def direction(self) -> tuple[str, str, bool, str]:
        return self.origin, self.destination, self.return_date is not None, self.baggage


@dataclass
class _Series:
    """Сводка одного тарифа. Замеры хранятся по времени, цены отдельно по величине."""
    rows: list[Observation] = field(default_factory=list)
    prices: list[int] = field(default_factory=list)
    sites: set[str] = field(default_factory=set)
    total: int = 0
    squares: int = 0
    min_day: date = date.min

    def add(self, obs: Observation) -> None:
        self.rows.append(obs)
        price = obs.min_price
        if not self.prices or price <= self.prices[0]:
            self.min_day = obs.obs_date
        insort(self.prices, price)
        self.total += price
        self.squares += price * price
        if obs.sites:
            self.sites.update(obs.sites.split(","))


def dedupe_daily(rows: list[Observation], *, mode: str = "first") -> list[Observation]:
    """Оставляет одно наблюдение на пару (тариф, дата поиска) для устранения перекоса подписок."""
    grouped: dict[tuple, list[Observation]] = defaultdict(list)
    for o in rows:
        grouped[(o.flight_key, o.baggage, o.obs_date)].append(o)
    result: list[Observation] = []
    for items in grouped.values():
        items.sort(key=lambda o: (o.observed_at or 0.0, o.search_id))
        if mode == "first":
            result.append(items[0])
        elif mode == "median":
            target = median(o.min_price for o in items)
            result.append(min(items, key=lambda o: (abs(o.min_price - target), o.observed_at or 0.0)))
        else:
            raise ValueError(f"Неизвестный режим дедупликации: {mode}")
    return sorted(result, key=lambda o: (o.obs_date, o.observed_at or 0.0, o.search_id))


def common_site_min(
    base: Observation,
    other: Observation,
    *,
    min_common: int = 2,
) -> tuple[int, int] | None:
    """Сравнивает минимумы на пересечении общих сайтов (S_0 ∩ S_1)."""
    if base.site_min_prices and other.site_min_prices:
        common = base.site_min_prices.keys() & other.site_min_prices.keys()
        required = min(min_common, len(base.site_min_prices))
        if len(common) < required:
            return None
        return (
            min(base.site_min_prices[s] for s in common),
            min(other.site_min_prices[s] for s in common),
        )
    if base.sites and base.sites == other.sites:
        return base.min_price, other.min_price
    return None


def _context(flights: dict[tuple, _Series]) -> tuple[dict, dict]:
    """Рассчитываем один раз на дату. Один голос на пару (тариф, день), без перекоса от подписок."""
    directions = defaultdict(list)
    buckets = defaultdict(list)
    for series in flights.values():
        daily = dedupe_daily(series.rows, mode="first")
        if not daily:
            continue
        first = daily[0]
        daily_prices = [o.min_price for o in daily]
        directions[first.direction].extend(p / first.adults for p in daily_prices)
        center = median(daily_prices)
        for o in daily:
            bucket = advice._bucket_for_days((o.depart - o.obs_date).days)
            if bucket:
                buckets[bucket].append(o.min_price / center)

    curve = {
        bucket: {"ratio": median(ratios), "samples": len(ratios)}
        for bucket, ratios in buckets.items() if len(ratios) >= MIN_CURVE_SAMPLES
    }
    return {key: median(prices) for key, prices in directions.items()}, curve


def _trend(past: list[Observation], obs: Observation, days: int) -> float | None:
    """Изменение в процентах от ближайшего замера с допуском в один или два дня."""
    target = obs.obs_date - timedelta(days=days)
    index = bisect_right(past, target, key=attrgetter("obs_date"))
    closest = min(past[max(0, index - 1):index + 1], key=lambda o: abs(o.obs_date - target), default=None)
    if closest is None or abs((closest.obs_date - target).days) > (1 if days == 3 else 2):
        return None
    return 100 * (obs.min_price - closest.min_price) / closest.min_price


def _stats(past: _Series, obs: Observation, direction_median: float | None) -> dict:
    # Не добавляем точку в общий ряд, пока не оценены все замеры с той же меткой времени.
    prices = past.prices.copy()
    insort(prices, obs.min_price)
    n = len(prices)
    total = past.total + obs.min_price
    squares = past.squares + obs.min_price ** 2
    # Выборочное стандартное отклонение через целые суммы без потери точности.
    variance = (n * squares - total * total) / (n * (n - 1)) if n > 1 else 0
    min_day = obs.obs_date if obs.min_price == prices[0] else past.min_day
    sites = set(obs.sites.split(",")) if obs.sites else set()
    seen = sites | past.sites
    # Линейная интерполяция 25-го процентиля, в том числе для двух замеров.
    i, remainder = divmod(n - 1, 4)
    p25 = prices[i] + (prices[min(i + 1, n - 1)] - prices[i]) * remainder / 4
    stats = {
        "samples": n, "last_price": obs.min_price, "median": median(prices), "p25": p25,
        "min": prices[0], "max": prices[-1], "days_since_min": (obs.obs_date - min_day).days,
        "percentile_of_last": 100 * (n - bisect_right(prices, obs.min_price)) / n,
        "volatility_pct": 100 * sqrt(variance) * n / total,
        "direction_median": direction_median, "site_coverage": len(sites) / len(seen) if seen else -1,
    }
    for days in (3, 7):
        change = _trend(past.rows, obs, days)
        stats[f"trend_{days}d_pct"] = change
        stats[f"trend_{days}d"] = None if change is None else (
            "up" if change > 2 else "down" if change < -2 else "flat"
        )
    return stats


def enrich(rows: list[Observation], *, target: Observation | None = None) -> None:
    """На входе замеры в рублях по времени. При выдаче достаточно одного target из rows.

    Направление и кривая используют только завершённые дни. Для конкретного рейса
    добавляем более ранние поиски за сегодня и текущую цену. Одновременные поиски
    не видят друг друга. Отложенные ответы, включая данные о покрытии, не читаем.
    """
    flights = defaultdict(_Series)
    for day, group in groupby(rows, key=attrgetter("obs_date")):
        if target is not None and day < target.obs_date:
            for o in group:
                flights[o.flight_key, o.baggage].add(o)
            continue
        cutoff = day - timedelta(days=LOOKBACK_DAYS)
        for key, series in list(flights.items()):
            if series.rows[0].obs_date < cutoff:
                del flights[key]
                start = bisect_left(series.rows, cutoff, key=attrgetter("obs_date"))
                for item in series.rows[start:]:
                    flights[key].add(item)
        directions, curve = _context(flights)
        for _, simultaneous in groupby(group, key=attrgetter("observed_at")):
            batch = list(simultaneous)
            for o in batch:
                if target is None or o is target:
                    o.stats = _stats(flights[o.flight_key, o.baggage], o, directions.get(o.direction))
                    o.curve = curve
                    if target is not None:
                        return
            for o in batch:
                flights[o.flight_key, o.baggage].add(o)


def _curve_ratios(curve: dict, days: int) -> tuple[float, float]:
    current = advice._bucket_for_days(days)
    ratio = curve.get(current, {}).get("ratio")
    if not ratio:
        return -1.0, -1.0
    closer = None
    for name, _, _ in advice.CURVE_BUCKETS:
        if name == current:
            break
        if name in curve:
            closer = curve[name]["ratio"]
    return ratio, closer / ratio if closer else -1.0


_UNSET = object()


def extract_features(
    obs: Observation, history: PriceHistory | None = None, precomputed_stats=_UNSET,
) -> list[float]:
    """Основной путь использует готовый срез enrich. Поддерживаем и старый формат route_stats."""
    if precomputed_stats is not _UNSET:
        stats = precomputed_stats
    elif obs.stats is None and history is not None:
        stats = history.route_stats(obs.query, now=obs.as_of.timestamp())
    else:
        stats = obs.stats
    stats = stats or {}
    price = obs.min_price
    center = stats.get("median") or obs.median_price or price
    p25 = stats.get("p25") or (center if stats.get("median") else obs.p25_price or center)
    days = (obs.depart - obs.obs_date).days
    direction = stats.get("direction_median")
    depart = obs.depart
    # Сезонные периоды высокого спроса в РФ, без привязки к переносам выходных.
    mmdd = depart.month * 100 + depart.day

    def change(d: int) -> float:
        value = stats.get(f"trend_{d}d_pct")
        if value is not None:
            return value
        return {"up": 1.0, "down": -1.0}.get(stats.get(f"trend_{d}d"), 0.0)

    values = [
        days, depart.weekday(), obs.obs_date.weekday(), depart.month, obs.obs_date.month,
        depart.weekday() >= 5, obs.obs_date.weekday() >= 5,
        price / center if center else 1, change(3), change(7), p25 / center if center else 1,
        max(1, stats.get("samples") or obs.samples),
        max(0, (obs.return_date - depart).days) if obs.return_date else 0, obs.return_date is not None,
        stats.get("trend_3d_pct", stats.get("trend_3d")) is not None,
        stats.get("trend_7d_pct", stats.get("trend_7d")) is not None,
        stats.get("percentile_of_last"), stats.get("volatility_pct"),
        price / stats["min"] if stats.get("min") else -1, price / stats["max"] if stats.get("max") else -1,
        stats.get("days_since_min"), price / obs.adults / direction if direction else -1,
        *_curve_ratios(obs.curve or {}, days),
        obs.sites.count(",") + 1 if obs.sites else 0, stats.get("site_coverage"), obs.offers,
        100 * (obs.second_price - price) / price if obs.second_price and price else -1,
        100 * (obs.third_price - price) / price if obs.third_price and price else -1,
        obs.adults, obs.baggage == "with", obs.baggage == "without",
        mmdd >= 1225 or mmdd <= 110, 428 <= mmdd <= 511,
        *calendar_features(obs.obs_date, depart, obs.return_date),
    ]
    return [float(v) if v is not None else -1.0 for v in values]
