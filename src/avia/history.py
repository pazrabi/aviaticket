"""История цен в SQLite: запоминает цену каждого билета, строит сводки и аналитику."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import statistics
import time
import uuid
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

from .config import DEFAULT_BG_HORIZONS_DAYS, Settings
from .models import Offer, Query, SiteResult
from .offers import baggage_state

# Если цена билета не изменилась и последняя запись свежее этого срока, новую строку не пишем
SAME_PRICE_TTL = 600.0
# Техническое имя SiteResult и подпись Offer в парсере Travelpayouts.
CACHED_PRICE_SITES = ("aviasales_cache", "aviasales (кэш)")

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_history (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id          TEXT NOT NULL,
    site              TEXT NOT NULL,
    origin            TEXT NOT NULL,
    destination       TEXT NOT NULL,
    depart            TEXT NOT NULL,
    return_date       TEXT,
    adults            INTEGER NOT NULL,
    price             INTEGER NOT NULL,
    currency          TEXT NOT NULL,
    observed_at       REAL NOT NULL,
    days_to_departure INTEGER,
    baggage           TEXT,
    airline           TEXT,
    flight_numbers    TEXT,
    depart_at         TEXT,
    search_id         TEXT,
    forecast_eligible INTEGER
);
CREATE INDEX IF NOT EXISTS ix_price_offer ON price_history (offer_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_price_route ON price_history (origin, destination, depart, return_date);
CREATE INDEX IF NOT EXISTS ix_price_observed_at ON price_history (observed_at);

CREATE TABLE IF NOT EXISTS route_daily (
    origin       TEXT NOT NULL,
    destination  TEXT NOT NULL,
    depart       TEXT NOT NULL,
    return_date  TEXT NOT NULL DEFAULT '',
    adults       INTEGER NOT NULL,
    day          TEXT NOT NULL,
    min_price    INTEGER NOT NULL,
    p25_price    REAL NOT NULL,
    median_price REAL NOT NULL,
    samples      INTEGER NOT NULL,
    PRIMARY KEY (origin, destination, depart, return_date, adults, day)
);
CREATE INDEX IF NOT EXISTS ix_route_daily_route ON route_daily (origin, destination, depart, return_date);

CREATE TABLE IF NOT EXISTS forecast_searches (
    origin       TEXT NOT NULL,
    destination  TEXT NOT NULL,
    depart       TEXT NOT NULL,
    return_date  TEXT NOT NULL DEFAULT '',
    adults       INTEGER NOT NULL,
    day          TEXT NOT NULL,
    search_id    TEXT NOT NULL,
    observed_at  REAL NOT NULL,
    currency     TEXT NOT NULL,
    baggage      TEXT NOT NULL DEFAULT '',
    sites        TEXT NOT NULL,
    price        INTEGER NOT NULL,
    second_price INTEGER,
    offers       INTEGER NOT NULL,
    third_price  INTEGER,
    site_min_prices       TEXT,
    cheapest_site         TEXT,
    cheapest_airline      TEXT,
    cheapest_flight_no    TEXT,
    cheapest_depart_hour  INTEGER,
    cheapest_transfers    INTEGER,
    cheapest_duration_min INTEGER,
    carrier_count         INTEGER,
    p50_offer_price       INTEGER,
    direct_min_price      INTEGER,
    PRIMARY KEY (origin, destination, depart, return_date, adults, day, search_id, currency, baggage)
);
CREATE INDEX IF NOT EXISTS ix_forecast_observed_at ON forecast_searches (observed_at);

CREATE TABLE IF NOT EXISTS scheduler_heartbeat (
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_heartbeat_ts ON scheduler_heartbeat (ts);

CREATE TABLE IF NOT EXISTS bg_collect_slots (
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    horizon         INTEGER NOT NULL,
    depart          TEXT NOT NULL,
    last_checked_at REAL,
    adults          INTEGER NOT NULL DEFAULT 1,
    return_date     TEXT,
    PRIMARY KEY (origin, destination, horizon)
);
CREATE TABLE IF NOT EXISTS bg_collect_daily (
    day      TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL
);
"""


_ForecastSearches = dict[tuple, list[tuple]]

_FORECAST_V2_COLUMNS = (
    ("third_price", "INTEGER"),
    ("site_min_prices", "TEXT"),
    ("cheapest_site", "TEXT"),
    ("cheapest_airline", "TEXT"),
    ("cheapest_flight_no", "TEXT"),
    ("cheapest_depart_hour", "INTEGER"),
    ("cheapest_transfers", "INTEGER"),
    ("cheapest_duration_min", "INTEGER"),
    ("carrier_count", "INTEGER"),
    ("p50_offer_price", "INTEGER"),
    ("direct_min_price", "INTEGER"),
)


def _parse_depart_hour(value: str | None) -> int | None:
    """Извлекает час вылета (0..23) из ISO-даты/времени или строки HH:MM."""
    if not value:
        return None
    text = str(value).strip()
    m = re.search(r"(?:T|\s|^)(\d{1,2}):\d{2}", text)
    if not m:
        return None
    hour = int(m.group(1))
    return hour if 0 <= hour <= 23 else None


def _parse_duration_min(value: str | int | None) -> int | None:
    """Переводит длительность ('2ч 35м', '2h 35m', '155') в минуты."""
    if value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip().lower()
    if not text:
        return None
    if text.isdigit():
        return int(text) if int(text) > 0 else None
    hours = re.search(r"(\d+)\s*(?:ч|h)", text)
    mins = re.search(r"(\d+)\s*(?:м|m)", text)
    if not hours and not mins:
        return None
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)
    return total if total > 0 else None


def _format_flight_no(value: list[str] | str | None) -> str | None:
    if isinstance(value, list):
        return ",".join(str(fn) for fn in value if fn) or None
    if isinstance(value, str):
        return value or None
    return None


def _offer_snapshot_tuple(site: str, price: int, ts: float, *,
                          airline: str | None = None,
                          flight_no: str | None = None,
                          depart_at: str | None = None,
                          transfers: int | None = None,
                          duration: str | int | None = None) -> tuple:
    return (site, price, ts, airline, flight_no, _parse_depart_hour(depart_at),
            transfers, _parse_duration_min(duration))


def matches_forecast_trip(depart: date, back: date | None, offer: Offer) -> bool:
    """Записываем итог продавца за весь запрос, только если есть все нужные плечи."""
    if offer.site in CACHED_PRICE_SITES or offer.price <= 0 or bool(back) != bool(offer.back):
        return False
    if offer.depart_at and offer.depart_at[:10] != depart.isoformat():
        return False
    if back and offer.back and offer.back.depart_at:
        return offer.back.depart_at[:10] == back.isoformat()
    return True


def _save_forecast_searches(db: sqlite3.Connection, searches: _ForecastSearches) -> None:
    """Снимок тарифа в конкретном поиске переживает очистку сырых офферов."""
    def rows():
        for key, offers in searches.items():
            norm = [item if len(item) == 8 else (*item, None, None, None, None, None) for item in offers]
            site_mins: dict[str, int] = {}
            carriers: set[str] = set()
            direct_prices: list[int] = []
            for site, price, _, airline, _, _, transfers, _ in norm:
                prev = site_mins.get(site)
                if prev is None or price < prev:
                    site_mins[site] = price
                if airline:
                    carriers.add(airline)
                if transfers == 0:
                    direct_prices.append(price)
            sites = ",".join(sorted(site_mins))
            prices = sorted(item[1] for item in norm)
            cheapest = min(norm, key=lambda item: (item[1], item[0]))
            # Сводка доступна только после поступления последнего оффера.
            observed_at = max(item[2] for item in norm)
            p50 = int(round(statistics.median(prices))) if prices else None
            yield (
                *key, observed_at, sites, prices[0],
                prices[1] if len(prices) > 1 else None,
                len(prices),
                prices[2] if len(prices) > 2 else None,
                json.dumps(site_mins, sort_keys=True, separators=(",", ":")),
                cheapest[0], cheapest[3], cheapest[4], cheapest[5], cheapest[6], cheapest[7],
                len(carriers) if carriers else None,
                p50,
                min(direct_prices) if direct_prices else None,
            )

    # При backfill сырые строки могут быть неполными из-за SAME_PRICE_TTL.
    # Не заменяем ими более полную выдачу, записанную в annotate.
    db.executemany(
        """INSERT INTO forecast_searches
             (origin, destination, depart, return_date, adults, day, search_id, currency, baggage,
              observed_at, sites, price, second_price, offers, third_price,
              site_min_prices, cheapest_site, cheapest_airline, cheapest_flight_no,
              cheapest_depart_hour, cheapest_transfers, cheapest_duration_min,
              carrier_count, p50_offer_price, direct_min_price)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT DO UPDATE SET
               observed_at = excluded.observed_at, sites = excluded.sites, price = excluded.price,
               second_price = excluded.second_price, offers = excluded.offers, third_price = excluded.third_price,
               site_min_prices = COALESCE(excluded.site_min_prices, site_min_prices),
               cheapest_site = COALESCE(excluded.cheapest_site, cheapest_site),
               cheapest_airline = COALESCE(excluded.cheapest_airline, cheapest_airline),
               cheapest_flight_no = COALESCE(excluded.cheapest_flight_no, cheapest_flight_no),
               cheapest_depart_hour = COALESCE(excluded.cheapest_depart_hour, cheapest_depart_hour),
               cheapest_transfers = COALESCE(excluded.cheapest_transfers, cheapest_transfers),
               cheapest_duration_min = COALESCE(excluded.cheapest_duration_min, cheapest_duration_min),
               carrier_count = COALESCE(excluded.carrier_count, carrier_count),
               p50_offer_price = COALESCE(excluded.p50_offer_price, p50_offer_price),
               direct_min_price = COALESCE(excluded.direct_min_price, direct_min_price)
           WHERE excluded.offers >= offers AND
               (observed_at, sites, price, second_price, offers, third_price,
                site_min_prices, cheapest_site, cheapest_airline, cheapest_flight_no,
                cheapest_depart_hour, cheapest_transfers, cheapest_duration_min,
                carrier_count, p50_offer_price, direct_min_price) IS NOT
               (excluded.observed_at, excluded.sites, excluded.price, excluded.second_price, excluded.offers,
                excluded.third_price, excluded.site_min_prices, excluded.cheapest_site, excluded.cheapest_airline,
                excluded.cheapest_flight_no, excluded.cheapest_depart_hour, excluded.cheapest_transfers,
                excluded.cheapest_duration_min, excluded.carrier_count, excluded.p50_offer_price,
                excluded.direct_min_price)""",
        rows(),
    )


def _normalize_date(val: date | datetime | str | None) -> date | None:
    """Приводит date, datetime или ISO-строку к объекту date."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        val_str = val.strip()
        if not val_str:
            return None
        if "T" in val_str or " " in val_str:
            return datetime.fromisoformat(val_str).date()
        return date.fromisoformat(val_str)
    return date.fromisoformat(str(val))


def _model_day_prices(min_p: float, p25_p: float, med_p: float, count: int) -> list[int]:
    """Моделирует распределение цен за день по min, p25, median и количеству замеров."""
    if count <= 0:
        return []
    if count == 1:
        return [int(round(min_p))]
    if count == 2:
        p2 = max(min_p, 2.0 * med_p - min_p)
        return [int(round(min_p)), int(round(p2))]

    iqr = max(0.0, med_p - p25_p)
    p75_est = med_p + iqr
    spread = max(0.0, med_p - min_p)
    max_est = max(p75_est, med_p + spread)

    prices: list[int] = []
    for i in range(count):
        frac = i / (count - 1)
        if frac <= 0.25:
            t = frac / 0.25
            val = min_p + t * (p25_p - min_p)
        elif frac <= 0.5:
            t = (frac - 0.25) / 0.25
            val = p25_p + t * (med_p - p25_p)
        elif frac <= 0.75:
            t = (frac - 0.5) / 0.25
            val = med_p + t * (p75_est - med_p)
        else:
            t = (frac - 0.75) / 0.25
            val = p75_est + t * (max_est - p75_est)
        prices.append(int(round(val)))
    return prices


def parse_seed_routes(seed_routes: list[str] | list[tuple[str, str]] | None) -> list[tuple[str, str]]:
    """Парсит seed-маршруты в список пар (origin, destination) в обе стороны."""
    if seed_routes is None:
        raw_seeds = ["MOW-LED", "MOW-AER", "MOW-KUF", "MOW-OVB", "MOW-SVX", "MOW-KZN"]
    else:
        raw_seeds = seed_routes

    routes: list[tuple[str, str]] = []
    seen = set()

    for item in raw_seeds:
        if isinstance(item, str):
            for part in item.split(","):
                part = part.strip()
                if "-" in part:
                    o, d = part.split("-", 1)
                    o, d = o.strip().upper(), d.strip().upper()
                    if o and d:
                        for r in [(o, d), (d, o)]:
                            if r not in seen:
                                seen.add(r)
                                routes.append(r)
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            o, d = str(item[0]).strip().upper(), str(item[1]).strip().upper()
            if o and d:
                for r in [(o, d), (d, o)]:
                    if r not in seen:
                        seen.add(r)
                        routes.append(r)
    return routes


class PriceHistory:
    parse_seed_routes = staticmethod(parse_seed_routes)
    def __init__(
        self,
        path: Path | str,
        max_offers_per_site: int | Any = None,
        history_max_offers_per_site: int | None = None,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if history_max_offers_per_site is not None:
            self._max_offers_per_site: int | None = int(history_max_offers_per_site)
        elif hasattr(max_offers_per_site, "history_max_offers_per_site"):
            self._max_offers_per_site = int(max_offers_per_site.history_max_offers_per_site)
        elif max_offers_per_site is not None:
            self._max_offers_per_site = int(max_offers_per_site)
        else:
            self._max_offers_per_site = None
        with self._connect() as db:
            db.executescript(SCHEMA)
            self._migrate(db)

    def _get_max_offers_per_site(self) -> int:
        if self._max_offers_per_site is not None:
            return self._max_offers_per_site
        env_val = os.getenv("HISTORY_MAX_OFFERS_PER_SITE", "").strip()
        if env_val:
            try:
                return int(env_val)
            except ValueError:
                pass
        return getattr(Settings, "history_max_offers_per_site", 15)

    @property
    def history_max_offers_per_site(self) -> int:
        return self._get_max_offers_per_site()

    @history_max_offers_per_site.setter
    def history_max_offers_per_site(self, val: int) -> None:
        self._max_offers_per_site = int(val)

    @property
    def max_offers_per_site(self) -> int:
        return self._get_max_offers_per_site()

    @max_offers_per_site.setter
    def max_offers_per_site(self, val: int) -> None:
        self._max_offers_per_site = int(val)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20)
        conn.execute("PRAGMA busy_timeout = 20000")
        return conn

    def _migrate(self, db: sqlite3.Connection) -> None:
        """Идемпотентно добавляет недостающие колонки и индексы к price_history."""
        fc_cols = {col[1] for col in db.execute("PRAGMA table_info(forecast_searches)")}
        for col_name, col_type in _FORECAST_V2_COLUMNS:
            if col_name not in fc_cols:
                db.execute(f"ALTER TABLE forecast_searches ADD COLUMN {col_name} {col_type}")
        info = db.execute("PRAGMA table_info(price_history)").fetchall()
        existing_cols = {col[1] for col in info}
        expected_cols = [
            ("days_to_departure", "INTEGER"),
            ("baggage", "TEXT"),
            ("airline", "TEXT"),
            ("flight_numbers", "TEXT"),
            ("depart_at", "TEXT"),
            ("search_id", "TEXT"),
            ("forecast_eligible", "INTEGER"),
        ]
        for col_name, col_type in expected_cols:
            if col_name not in existing_cols:
                db.execute(f"ALTER TABLE price_history ADD COLUMN {col_name} {col_type}")
        db.execute(
            "CREATE INDEX IF NOT EXISTS ix_price_route_obs "
            "ON price_history (origin, destination, depart, return_date, observed_at)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS ix_price_search_id "
            "ON price_history (search_id)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS ix_price_observed_at "
            "ON price_history (observed_at)"
        )
        info_slots = db.execute("PRAGMA table_info(bg_collect_slots)").fetchall()
        existing_slot_cols = {col[1] for col in info_slots}
        if "last_checked_at" not in existing_slot_cols:
            db.execute("ALTER TABLE bg_collect_slots ADD COLUMN last_checked_at REAL")
        if "adults" not in existing_slot_cols:
            db.execute("ALTER TABLE bg_collect_slots ADD COLUMN adults INTEGER NOT NULL DEFAULT 1")
        if "return_date" not in existing_slot_cols:
            db.execute("ALTER TABLE bg_collect_slots ADD COLUMN return_date TEXT")

    def annotate(
        self,
        q: Query,
        results: Iterable[SiteResult],
        now: float | None = None,
        search_id: str | None = None,
        max_offers_per_site: int | None = None,
        history_max_offers_per_site: int | None = None,
    ) -> None:
        """Проставляет prev_price/prev_at/min_price у билетов и записывает текущие цены."""
        now = time.time() if now is None else float(now)
        search_id = search_id or uuid.uuid4().hex[:12]
        res_list = list(results)
        offers = [o for r in res_list if r.ok for o in r.offers if o.offer_id]
        if not offers:
            return

        depart_date = _normalize_date(q.depart)
        if depart_date is None:
            return
        obs_date = datetime.fromtimestamp(now).date()
        days_to_dep = (depart_date - obs_date).days
        ret_date = _normalize_date(q.return_date)
        ret = ret_date.isoformat() if ret_date else None

        # Лимит предложений на один сайт для записи в историю (0 = без ограничения)
        if history_max_offers_per_site is not None:
            cap = int(history_max_offers_per_site)
        elif max_offers_per_site is not None:
            cap = int(max_offers_per_site)
        else:
            cap = self.history_max_offers_per_site

        # Отбираем самые дешёвые билеты по каждому сайту (SiteResult.site) для записи в историю
        to_record_ids: set[int] = set()
        excluded_ids = {id(o) for r in res_list if r.partial or r.site in CACHED_PRICE_SITES for o in r.offers}
        by_site: dict[str, list[Offer]] = {}
        for r in res_list:
            if not r.ok or getattr(r, "cached", False) or getattr(r, "cached_age", None) is not None:
                continue
            site_offers = [o for o in r.offers if o.offer_id]
            if site_offers:
                by_site.setdefault(r.site, []).extend(site_offers)

        for site_offers in by_site.values():
            if cap > 0:
                cheapest = sorted(site_offers, key=lambda o: o.price)[:cap]
            else:
                cheapest = site_offers
            for o in cheapest:
                to_record_ids.add(id(o))

        search_key = (q.origin, q.destination, depart_date.isoformat(), ret or "", q.adults,
                      obs_date.isoformat(), search_id)
        searches: _ForecastSearches = defaultdict(list)
        with self._connect() as db:
            for o in offers:
                # один и тот же рейс может идти в разных тарифах (с багажом и без):
                # предыдущую цену ищем только среди записей с тем же состоянием багажа
                b_state = baggage_state(o)
                baggage = "with" if b_state is True else ("without" if b_state is False else None)
                # Идентификатор предложения сам по себе не содержит маршрут и число пассажиров.
                # Два тарифа в одном замере не являются изменением цены во времени.
                match = ("WHERE offer_id = ? AND currency = ? AND baggage IS ? "
                         "AND origin = ? AND destination = ? AND depart = ? AND return_date IS ? "
                         "AND adults = ? AND search_id IS NOT ? ")
                params = (o.offer_id, o.currency, baggage, q.origin, q.destination,
                          depart_date.isoformat(), ret, q.adults, search_id)
                last = db.execute(
                    "SELECT price, observed_at FROM price_history " + match +
                    "ORDER BY observed_at DESC, id DESC LIMIT 1", params,
                ).fetchone()
                low = db.execute(
                    "SELECT MIN(price) FROM price_history " + match, params,
                ).fetchone()
                if last is not None:
                    o.prev_price, o.prev_at = int(last[0]), float(last[1])
                    o.min_price = int(low[0]) if low and low[0] is not None else None

                # В историю пишем только самые дешёвые варианты сайта в этом поиске (и не пишем из кеша)
                if id(o) not in to_record_ids or getattr(o, "cached_age", None) is not None:
                    continue

                # TTL может скрыть неизменившийся минимум одного из продавцов,
                # даже когда у других продавцов появились новые предложения.
                eligible = id(o) not in excluded_ids and matches_forecast_trip(depart_date, ret_date, o)
                if eligible and o.site and o.currency:
                    searches[(*search_key, o.currency, baggage or "")].append(_offer_snapshot_tuple(
                        o.site, o.price, now,
                        airline=o.airline,
                        flight_no=_format_flight_no(o.flight_numbers),
                        depart_at=o.depart_at or o.depart_time or None,
                        transfers=o.transfers,
                        duration=o.duration,
                    ))

                fresh_same = last is not None and int(last[0]) == o.price and now - float(last[1]) < SAME_PRICE_TTL
                if fresh_same:
                    continue

                airline = o.airline
                if isinstance(o.flight_numbers, list):
                    flight_numbers = ",".join(str(fn) for fn in o.flight_numbers) if o.flight_numbers else None
                elif isinstance(o.flight_numbers, str):
                    flight_numbers = o.flight_numbers or None
                else:
                    flight_numbers = None
                depart_at = o.depart_at or o.depart_time or None

                db.execute(
                    "INSERT INTO price_history "
                    "(offer_id, site, origin, destination, depart, return_date, adults, price, currency, observed_at, "
                    "days_to_departure, baggage, airline, flight_numbers, depart_at, search_id, forecast_eligible) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        o.offer_id, o.site, q.origin, q.destination, depart_date.isoformat(),
                        ret, q.adults, o.price, o.currency, now,
                        days_to_dep, baggage, airline, flight_numbers, depart_at, search_id, int(eligible),
                    ),
                )
            if db.total_changes and searches:
                _save_forecast_searches(db, searches)

    def get_forecast_searches(
        self, *, since: date | None = None, until: float | None = None,
    ) -> list[sqlite3.Row]:
        """Все тарифы от начала местного дня since до метки времени until включительно."""
        conditions = []
        params = []
        if since is not None:
            conditions.append("observed_at >= ?")
            params.append(datetime.combine(since, dt_time.min).timestamp())
        if until is not None:
            conditions.append("observed_at <= ?")
            params.append(until)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with closing(self._connect()) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM forecast_searches" + where + " ORDER BY observed_at, search_id, currency, baggage",
                params,
            ).fetchall()

    def rebuild_route_daily(self, day: date | None = None) -> int:
        """Пересчитывает сводки route_daily из сырых записей за указанный день (или за вчера и сегодня)."""
        d_norm = _normalize_date(day) if day is not None else None
        if d_norm is not None:
            target_days = [d_norm]
        else:
            today = date.today()
            target_days = [today - timedelta(days=1), today]

        total_written = 0
        with self._connect() as db:
            for d in target_days:
                day_str = d.isoformat()
                start_ts = datetime.combine(d, dt_time.min).timestamp()
                end_ts = datetime.combine(d + timedelta(days=1), dt_time.min).timestamp()
                rows = db.execute(
                    "SELECT origin, destination, depart, COALESCE(return_date, ''), adults, "
                    "price, search_id, observed_at, site, currency, COALESCE(baggage, ''), "
                    "forecast_eligible, airline, flight_numbers, depart_at "
                    "FROM price_history "
                    "WHERE observed_at >= ? AND observed_at < ?",
                    (start_ts, end_ts),
                ).fetchall()
                if not rows:
                    continue

                routes: dict[tuple, dict[str, list[int]]] = {}
                searches: _ForecastSearches = defaultdict(list)
                for (origin, destination, depart, ret, adults, price, s_id, obs_at, site,
                     currency, baggage, valid, airline, flight_numbers, depart_at) in rows:
                    route_key = (origin, destination, depart, ret, adults)
                    if route_key not in routes:
                        routes[route_key] = {}
                    sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
                    if sample_key not in routes[route_key]:
                        routes[route_key][sample_key] = []
                    routes[route_key][sample_key].append(int(price))
                    # NULL у старых записей, где полнота маршрута не сохранялась.
                    if valid != 0 and site and site not in CACHED_PRICE_SITES and price > 0 and currency:
                        key = (*route_key, day_str, sample_key, currency, baggage)
                        searches[key].append(_offer_snapshot_tuple(
                            site, price, obs_at,
                            airline=airline,
                            flight_no=flight_numbers,
                            depart_at=depart_at,
                        ))

                _save_forecast_searches(db, searches)
                for (origin, destination, depart, ret, adults), samples_dict in routes.items():
                    # samples, min_price, p25_price и median_price рассчитываются по реально записанным
                    # в price_history строкам: для каждого замера (search_id) берётся минимум цен среди
                    # сохранённых офферов. Так как annotate сохраняет самые дешёвые варианты каждого сайта
                    # (до history_max_offers_per_site), минимум замера min(prices) и дневной min_p не искажаются,
                    # а samples отражает число замеров маршрута за день.
                    best_prices = [min(prices) for prices in samples_dict.values()]
                    if not best_prices:
                        continue
                    samples_count = len(best_prices)
                    min_p = min(best_prices)
                    med_p = float(statistics.median(best_prices))
                    if len(best_prices) >= 2:
                        p25_p = float(statistics.quantiles(best_prices, n=4)[0])
                    else:
                        p25_p = float(best_prices[0])

                    db.execute(
                        "INSERT INTO route_daily "
                        "(origin, destination, depart, return_date, adults, day, min_price, p25_price, median_price, samples) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(origin, destination, depart, return_date, adults, day) DO UPDATE SET "
                        "min_price = excluded.min_price, "
                        "p25_price = excluded.p25_price, "
                        "median_price = excluded.median_price, "
                        "samples = excluded.samples "
                        "WHERE (min_price, p25_price, median_price, samples) IS NOT "
                        "(excluded.min_price, excluded.p25_price, excluded.median_price, excluded.samples)",
                        (origin, destination, depart, ret, adults, day_str, min_p, p25_p, med_p, samples_count),
                    )
                    total_written += 1

        return total_written

    def rebuild_all_route_daily(self) -> int:
        """Пересчитывает сводки route_daily для всех дней, встречающихся в price_history."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT DATE(observed_at, 'unixepoch', 'localtime') FROM price_history"
            ).fetchall()
        total = 0
        for r in rows:
            if r and r[0]:
                total += self.rebuild_route_daily(date.fromisoformat(r[0]))
        return total

    def count_departed_flights(self, today: date | None = None) -> int:
        """Число различных рейсов (маршрут+вылет) с depart < today в route_daily/price_history."""
        today_date = _normalize_date(today) or date.today()
        today_str = today_date.isoformat()
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM ("
                "  SELECT origin, destination, depart, return_date, adults FROM route_daily WHERE depart < ? "
                "  UNION "
                "  SELECT origin, destination, depart, COALESCE(return_date, '') AS return_date, adults FROM price_history WHERE depart < ?"
                ")",
                (today_str, today_str),
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def prune(self, keep_days: int = 45, now: float | None = None) -> int:
        """Сворачивает старые дни в route_daily и удаляет сырые записи старше keep_days."""
        now = time.time() if now is None else float(now)
        # Выравниваем границу чистки по началу календарного дня, чтобы дни не удалялись частично
        cutoff_day = datetime.fromtimestamp(now).date() - timedelta(days=keep_days)
        cutoff_ts = datetime.combine(cutoff_day, dt_time.min).timestamp()

        with self._connect() as db:
            min_row = db.execute(
                "SELECT MIN(observed_at) FROM price_history WHERE observed_at < ?",
                (cutoff_ts,),
            ).fetchone()
            if not min_row or min_row[0] is None:
                return 0
            min_day = datetime.fromtimestamp(min_row[0]).date()

            # Пересчёт идемпотентен, поэтому сворачиваем каждый день с сырыми записями:
            # так поздние замеры уже частично свёрнутого дня не пропадут при удалении.
            cur_day = min_day
            days_to_rebuild = []
            while cur_day < cutoff_day:
                day_start = datetime.combine(cur_day, dt_time.min).timestamp()
                day_end = datetime.combine(cur_day + timedelta(days=1), dt_time.min).timestamp()
                has_records = db.execute(
                    "SELECT 1 FROM price_history WHERE observed_at >= ? AND observed_at < ? LIMIT 1",
                    (day_start, day_end),
                ).fetchone()
                if has_records:
                    days_to_rebuild.append(cur_day)
                cur_day += timedelta(days=1)

        for d in days_to_rebuild:
            self.rebuild_route_daily(d)

        with self._connect() as db:
            cursor = db.execute("DELETE FROM price_history WHERE observed_at < ?", (cutoff_ts,))
            return cursor.rowcount

    def record_heartbeat(self, now: float | None = None) -> None:
        """Записывает отметку времени работы планировщика (хранит не более 5000 последних)."""
        ts = time.time() if now is None else float(now)
        with self._connect() as db:
            db.execute("INSERT INTO scheduler_heartbeat (ts) VALUES (?)", (ts,))
            db.execute(
                "DELETE FROM scheduler_heartbeat WHERE rowid NOT IN "
                "(SELECT rowid FROM scheduler_heartbeat ORDER BY ts DESC, rowid DESC LIMIT 5000)"
            )

    def coverage(self, since: float, until: float, gap_seconds: float = 3600.0) -> dict:
        """Возвращает информацию о покрытии: covered_seconds и список интервалов-пропусков gaps."""
        if until <= since:
            return {"covered_seconds": 0.0, "gaps": []}

        with self._connect() as db:
            prev_row = db.execute(
                "SELECT ts FROM scheduler_heartbeat WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                (since,),
            ).fetchone()
            mid_rows = db.execute(
                "SELECT ts FROM scheduler_heartbeat WHERE ts > ? AND ts < ? ORDER BY ts ASC",
                (since, until),
            ).fetchall()
            next_row = db.execute(
                "SELECT ts FROM scheduler_heartbeat WHERE ts >= ? ORDER BY ts ASC LIMIT 1",
                (until,),
            ).fetchone()

        raw_points: list[float] = []
        if prev_row:
            raw_points.append(float(prev_row[0]))
        for r in mid_rows:
            raw_points.append(float(r[0]))
        if next_row:
            raw_points.append(float(next_row[0]))

        if not raw_points:
            return {
                "covered_seconds": 0.0,
                "gaps": [(float(since), float(until))],
            }

        # До until не было ни одной метки: метка из будущего не доказывает работу в прошлом
        if not prev_row and not mid_rows:
            return {"covered_seconds": 0.0, "gaps": [(float(since), float(until))]}

        raw_gaps: list[tuple[float, float]] = []
        first_pt = raw_points[0]
        if first_pt > since and (first_pt - since) > gap_seconds:
            raw_gaps.append((float(since), min(float(until), float(first_pt))))

        for p1, p2 in zip(raw_points, raw_points[1:]):
            if p2 - p1 > gap_seconds:
                g_start = max(float(since), float(p1))
                g_end = min(float(until), float(p2))
                if g_start < g_end:
                    raw_gaps.append((g_start, g_end))

        last_pt = raw_points[-1]
        if last_pt < until and (until - last_pt) > gap_seconds:
            g_start = max(float(since), float(last_pt))
            raw_gaps.append((g_start, float(until)))

        # Объединение перекрывающихся или соприкасающихся интервалов
        merged_gaps: list[tuple[float, float]] = []
        for start, end in raw_gaps:
            if not merged_gaps:
                merged_gaps.append((start, end))
            else:
                last_s, last_e = merged_gaps[-1]
                if start <= last_e:
                    merged_gaps[-1] = (last_s, max(last_e, end))
                else:
                    merged_gaps.append((start, end))

        gap_total = sum(end - start for start, end in merged_gaps)
        covered = max(0.0, (until - since) - gap_total)
        return {
            "covered_seconds": round(covered, 3),
            "gaps": merged_gaps,
        }

    def route_stats(self, q: Query, now: float | None = None) -> dict | None:
        """Возвращает аналитику по маршруту: samples, min, median, p25, last_price, percentile_of_last, trends, volatility."""
        depart_d = _normalize_date(q.depart)
        depart_str = depart_d.isoformat() if depart_d else str(q.depart)
        ret_d = _normalize_date(q.return_date)
        ret_str = ret_d.isoformat() if ret_d else None
        ret_daily = ret_str or ""

        now_ts = float(now) if now is not None else None
        day_limit = datetime.fromtimestamp(now_ts).date().isoformat() if now_ts is not None else None

        with self._connect() as db:
            if ret_str is None:
                cond_ret = "return_date IS NULL"
                params: list[object] = [q.origin, q.destination, depart_str, q.adults]
                time_cond = ""
                if now_ts is not None:
                    time_cond = " AND observed_at <= ?"
                    params.append(now_ts)
                raw_rows = db.execute(
                    "SELECT price, search_id, observed_at FROM price_history "
                    f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ?{time_cond} "
                    "ORDER BY observed_at ASC",
                    tuple(params),
                ).fetchall()
            else:
                cond_ret = "return_date = ?"
                params = [q.origin, q.destination, depart_str, ret_str, q.adults]
                time_cond = ""
                if now_ts is not None:
                    time_cond = " AND observed_at <= ?"
                    params.append(now_ts)
                raw_rows = db.execute(
                    "SELECT price, search_id, observed_at FROM price_history "
                    f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ?{time_cond} "
                    "ORDER BY observed_at ASC",
                    tuple(params),
                ).fetchall()

            daily_params: list[object] = [q.origin, q.destination, depart_str, ret_daily, q.adults]
            daily_time_cond = ""
            if day_limit is not None:
                daily_time_cond = " AND day <= ?"
                daily_params.append(day_limit)

            daily_rows = db.execute(
                "SELECT day, min_price, p25_price, median_price, samples FROM route_daily "
                f"WHERE origin = ? AND destination = ? AND depart = ? AND return_date = ? AND adults = ?{daily_time_cond} "
                "ORDER BY day ASC",
                tuple(daily_params),
            ).fetchall()

        # Группируем сырые строки по замерам поиска
        raw_searches_dict: dict[str, dict] = {}
        for price, s_id, obs_at in raw_rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in raw_searches_dict:
                raw_searches_dict[sample_key] = {"prices": [], "ts": obs_at}
            raw_searches_dict[sample_key]["prices"].append(int(price))
            raw_searches_dict[sample_key]["ts"] = min(raw_searches_dict[sample_key]["ts"], obs_at)

        raw_samples: list[tuple[float, int, str]] = []
        for s in raw_searches_dict.values():
            best_p = min(s["prices"])
            ts = float(s["ts"])
            day_s = datetime.fromtimestamp(ts).date().isoformat()
            raw_samples.append((ts, best_p, day_s))
        raw_samples.sort(key=lambda x: x[0])

        raw_days = {s[2] for s in raw_samples}

        # Добавляем дни из route_daily, которых нет в сырых записях (свёрнутые)
        older_samples: list[tuple[float, int]] = []
        for day_val, min_p, p25_p, med_p, count in daily_rows:
            if day_val not in raw_days:
                d_obj = date.fromisoformat(day_val)
                day_ts = datetime.combine(d_obj, dt_time(12, 0)).timestamp()
                day_prices = _model_day_prices(float(min_p), float(p25_p), float(med_p), int(count))
                for p in day_prices:
                    older_samples.append((day_ts, p))

        combined: list[tuple[float, int]] = older_samples + [(s[0], s[1]) for s in raw_samples]
        combined.sort(key=lambda x: x[0])

        total_samples = len(combined)
        if total_samples < 3:
            return None

        prices = [p for _, p in combined]
        last_price = raw_samples[-1][1] if raw_samples else combined[-1][1]
        min_price = min(prices)
        med_price = float(statistics.median(prices))
        if len(prices) >= 2:
            p25_price = float(statistics.quantiles(prices, n=4)[0])
        else:
            p25_price = float(prices[0])

        expensive_count = sum(1 for p in prices if p > last_price)
        percentile_of_last = round((expensive_count / len(prices)) * 100.0, 1)

        trend_3d = self._trend(combined, days=3)
        trend_7d = self._trend(combined, days=7)

        mean_price = statistics.mean(prices)
        stdev_price = statistics.stdev(prices) if len(prices) >= 2 else 0.0
        volatility_pct = round((stdev_price / mean_price) * 100.0, 1) if mean_price > 0 else None

        return {
            "samples": total_samples,
            "min": min_price,
            "median": med_price,
            "p25": p25_price,
            "last_price": last_price,
            "percentile_of_last": percentile_of_last,
            "trend_3d": trend_3d,
            "trend_7d": trend_7d,
            "volatility_pct": volatility_pct,
        }

    @staticmethod
    def _trend(samples_with_ts: list[tuple[float, int]], days: int) -> str | None:
        if not samples_with_ts:
            return None
        first_ts = samples_with_ts[0][0]
        last_ts, last_price = samples_with_ts[-1]
        # Проверяем, что временной охват достаточен для оценки тренда
        if (last_ts - first_ts) < days * 0.8 * 86400.0:
            return None

        target_ts = last_ts - days * 86400.0
        past = [s for s in samples_with_ts if s[0] < last_ts]
        if not past:
            return None
        best = min(past, key=lambda s: abs(s[0] - target_ts))
        max_dist = min(0.8 * 86400.0, days * 0.25 * 86400.0)
        if abs(best[0] - target_ts) > max_dist:
            return None
        old_price = best[1]
        if old_price <= 0:
            return None
        diff_pct = (last_price - old_price) / float(old_price)
        if diff_pct > 0.02:
            return "up"
        elif diff_pct < -0.02:
            return "down"
        else:
            return "flat"

    def route_series(
        self,
        q: Query,
        days: int = 30,
        now: float | None = None,
    ) -> list[tuple[float, int]]:
        """Точки (timestamp, лучшая цена замера) для графика маршрута q за указанное число дней."""
        if days <= 0:
            return []
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0

        depart_d = _normalize_date(q.depart)
        depart_str = depart_d.isoformat() if depart_d else str(q.depart)
        ret_d = _normalize_date(q.return_date)
        ret_str = ret_d.isoformat() if ret_d else None
        ret_daily = ret_str or ""

        with self._connect() as db:
            if ret_str is None:
                cond_ret = "return_date IS NULL"
                raw_rows = db.execute(
                    "SELECT price, search_id, observed_at FROM price_history "
                    f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ? "
                    "AND observed_at >= ? AND observed_at <= ? "
                    "ORDER BY observed_at ASC",
                    (q.origin, q.destination, depart_str, q.adults, since_ts, now_ts),
                ).fetchall()
            else:
                cond_ret = "return_date = ?"
                raw_rows = db.execute(
                    "SELECT price, search_id, observed_at FROM price_history "
                    f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ? "
                    "AND observed_at >= ? AND observed_at <= ? "
                    "ORDER BY observed_at ASC",
                    (q.origin, q.destination, depart_str, ret_str, q.adults, since_ts, now_ts),
                ).fetchall()

            daily_rows = db.execute(
                "SELECT day, median_price FROM route_daily "
                "WHERE origin = ? AND destination = ? AND depart = ? AND return_date = ? AND adults = ? "
                "ORDER BY day ASC",
                (q.origin, q.destination, depart_str, ret_daily, q.adults),
            ).fetchall()

        raw_searches_dict: dict[str, dict] = {}
        for price, s_id, obs_at in raw_rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in raw_searches_dict:
                raw_searches_dict[sample_key] = {"prices": [], "ts": obs_at}
            raw_searches_dict[sample_key]["prices"].append(int(price))
            raw_searches_dict[sample_key]["ts"] = min(raw_searches_dict[sample_key]["ts"], obs_at)

        raw_samples: list[tuple[float, int, str]] = []
        for s in raw_searches_dict.values():
            best_p = min(s["prices"])
            ts = float(s["ts"])
            day_s = datetime.fromtimestamp(ts).date().isoformat()
            raw_samples.append((ts, best_p, day_s))

        raw_days = {s[2] for s in raw_samples}

        older_samples: list[tuple[float, int]] = []
        for day_val, med_p in daily_rows:
            d_obj = date.fromisoformat(day_val)
            day_ts = datetime.combine(d_obj, dt_time(12, 0)).timestamp()
            if day_ts < since_ts or day_ts > now_ts:
                continue
            if day_val not in raw_days:
                older_samples.append((day_ts, int(round(float(med_p)))))

        combined: list[tuple[float, int]] = older_samples + [(s[0], s[1]) for s in raw_samples]
        combined.sort(key=lambda x: x[0])
        return combined

    def route_search_minima(
        self,
        q: Query,
        since_ts: float,
        until_ts: float | None = None,
    ) -> list[int]:
        """Список лучших цен каждого замера для маршрута q за указанный период времени."""
        depart_d = _normalize_date(q.depart)
        depart_str = depart_d.isoformat() if depart_d else str(q.depart)
        ret_d = _normalize_date(q.return_date)
        ret_str = ret_d.isoformat() if ret_d else None

        since_val = float(since_ts)
        until_val = float(until_ts) if until_ts is not None else None

        cond_ret = "return_date IS NULL" if ret_str is None else "return_date = ?"
        sql = (
            "SELECT price, search_id, observed_at FROM price_history "
            f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ? "
            "AND observed_at >= ? "
        )
        params: list[object] = [q.origin, q.destination, depart_str]
        if ret_str is not None:
            params.append(ret_str)
        params.extend([q.adults, since_val])

        if until_val is not None:
            sql += "AND observed_at <= ? "
            params.append(until_val)

        sql += "ORDER BY observed_at ASC"

        with self._connect() as db:
            rows = db.execute(sql, tuple(params)).fetchall()

        searches: dict[str, dict] = {}
        for price, s_id, obs_at in rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in searches:
                searches[sample_key] = {"prices": [], "ts": obs_at}
            searches[sample_key]["prices"].append(int(price))
            searches[sample_key]["ts"] = min(searches[sample_key]["ts"], obs_at)

        ordered = sorted(searches.values(), key=lambda s: s["ts"])
        return [min(s["prices"]) for s in ordered]

    def cheapest_site_stats(
        self,
        q: Query,
        days: int = 30,
        now: float | None = None,
    ) -> list[tuple[str, int, int]]:
        """По сайтам маршрута q: (site, число побед, число участий), сортировка по числу побед по убыванию."""
        if days <= 0:
            return []
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0

        depart_d = _normalize_date(q.depart)
        depart_str = depart_d.isoformat() if depart_d else str(q.depart)
        ret_d = _normalize_date(q.return_date)
        ret_str = ret_d.isoformat() if ret_d else None

        cond_ret = "return_date IS NULL" if ret_str is None else "return_date = ?"
        sql = (
            "SELECT site, price, search_id, observed_at FROM price_history "
            f"WHERE origin = ? AND destination = ? AND depart = ? AND {cond_ret} AND adults = ? "
            "AND observed_at >= ? AND observed_at <= ? "
            "ORDER BY observed_at ASC"
        )
        params: list[object] = [q.origin, q.destination, depart_str]
        if ret_str is not None:
            params.append(ret_str)
        params.extend([q.adults, since_ts, now_ts])

        with self._connect() as db:
            rows = db.execute(sql, tuple(params)).fetchall()

        searches: dict[str, dict[str, list[int]]] = {}
        for site, price, s_id, obs_at in rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in searches:
                searches[sample_key] = {}
            if site not in searches[sample_key]:
                searches[sample_key][site] = []
            searches[sample_key][site].append(int(price))

        wins: dict[str, int] = {}
        participated: dict[str, int] = {}

        for sample_key, site_prices in searches.items():
            all_prices = [p for prices in site_prices.values() for p in prices]
            if not all_prices:
                continue
            best_p = min(all_prices)

            for site, prices in site_prices.items():
                participated[site] = participated.get(site, 0) + 1
                if min(prices) == best_p:
                    wins[site] = wins.get(site, 0) + 1

        stats = [
            (site, wins.get(site, 0), participated[site])
            for site in participated
        ]
        stats.sort(key=lambda x: (-x[1], -x[2], x[0]))
        return stats

    def popular_routes(
        self,
        limit: int = 10,
        days: int = 7,
        now: float | None = None,
    ) -> list[tuple[str, str, int]]:
        """Популярные направления за days дней: (origin, destination, число поисков) по убыванию."""
        if limit <= 0 or days <= 0:
            return []
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0

        # Замер (поиск) считается в SQLite: одна строка на search_id, а для старых строк без него —
        # на observed_at. В Python приходят тысячи строк, а не все цены окна (100 тыс. и больше)
        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, NULLIF(search_id, ''), MIN(observed_at) FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ? "
                "GROUP BY origin, destination, COALESCE(NULLIF(search_id, ''), observed_at)",
                (since_ts, now_ts),
            ).fetchall()

        route_samples: dict[tuple[str, str], set[str]] = {}
        for origin, destination, s_id, obs_at in rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            key = (origin, destination)
            if key not in route_samples:
                route_samples[key] = set()
            route_samples[key].add(sample_key)

        result = [
            (orig, dest, len(samples))
            for (orig, dest), samples in route_samples.items()
        ]
        result.sort(key=lambda x: (-x[2], x[0], x[1]))
        return result[:limit]

    def price_curve(
        self,
        days: int = 180,
        now: float | None = None,
        min_samples: int = 30,
    ) -> dict[str, dict]:
        """Кривая цены от числа дней до вылета по всем маршрутам сразу.

        Корзины days_to_departure: «0-7», «8-14», «15-21», «22-30», «31-60», «61+».
        Для каждого замера вычисляется отношение лучшей цены замера к медиане маршрута за тот же период,
        затем по каждой корзине берётся медиана отношений. Корзины с samples < min_samples не включаются.
        """
        if days <= 0:
            return {}
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0

        # Строки одного замера с теми же observed_at и days_to_departure сворачиваются в SQLite
        # до лучшей цены (MIN): ниже от цен замера берётся только минимум, остальные поля у них
        # совпадают. В Python приходит строка на замер, а не на каждую цену окна
        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, depart, COALESCE(return_date, ''), adults, "
                "MIN(price), NULLIF(search_id, ''), observed_at, days_to_departure "
                "FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ? "
                "GROUP BY origin, destination, depart, COALESCE(return_date, ''), adults, "
                "NULLIF(search_id, ''), observed_at, days_to_departure "
                "ORDER BY observed_at ASC",
                (since_ts, now_ts),
            ).fetchall()

        if not rows:
            return {}

        routes: dict[tuple, dict[str, dict]] = {}
        for origin, destination, depart, ret, adults, price, s_id, obs_at, days_dep in rows:
            route_key = (origin, destination, depart, ret, adults)
            if route_key not in routes:
                routes[route_key] = {}
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in routes[route_key]:
                if days_dep is not None:
                    d_val = int(days_dep)
                else:
                    dep_d = _normalize_date(depart)
                    obs_d = datetime.fromtimestamp(obs_at).date()
                    d_val = (dep_d - obs_d).days if dep_d is not None else None
                routes[route_key][sample_key] = {
                    "prices": [],
                    "days_to_departure": d_val,
                }
            elif routes[route_key][sample_key]["days_to_departure"] is None and days_dep is not None:
                routes[route_key][sample_key]["days_to_departure"] = int(days_dep)

            routes[route_key][sample_key]["prices"].append(int(price))

        bucket_order = ["0-7", "8-14", "15-21", "22-30", "31-60", "61+"]
        bucket_ratios: dict[str, list[float]] = {b: [] for b in bucket_order}

        for searches in routes.values():
            sample_best_prices: list[int] = []
            for s_data in searches.values():
                if s_data["prices"]:
                    best_p = min(s_data["prices"])
                    s_data["best_price"] = best_p
                    sample_best_prices.append(best_p)

            if not sample_best_prices:
                continue

            route_median = float(statistics.median(sample_best_prices))
            if route_median <= 0:
                continue

            for s_data in searches.values():
                best_p = s_data.get("best_price")
                d = s_data.get("days_to_departure")
                if best_p is None or d is None or d < 0:
                    continue

                ratio = best_p / route_median

                b_name = None
                if 0 <= d <= 7:
                    b_name = "0-7"
                elif 8 <= d <= 14:
                    b_name = "8-14"
                elif 15 <= d <= 21:
                    b_name = "15-21"
                elif 22 <= d <= 30:
                    b_name = "22-30"
                elif 31 <= d <= 60:
                    b_name = "31-60"
                elif d >= 61:
                    b_name = "61+"

                if b_name is not None:
                    bucket_ratios[b_name].append(ratio)

        result: dict[str, dict] = {}
        for b in bucket_order:
            ratios = bucket_ratios[b]
            if len(ratios) >= max(1, min_samples):
                result[b] = {
                    "ratio": round(float(statistics.median(ratios)), 4),
                    "samples": len(ratios),
                }
        return result

    def get_bg_slots(self) -> dict[tuple[str, str, int], date]:
        """Возвращает сохранённые слоты {(origin, destination, horizon): depart_date}."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, horizon, depart FROM bg_collect_slots"
            ).fetchall()
        res: dict[tuple[str, str, int], date] = {}
        for orig, dest, h, dep in rows:
            d = _normalize_date(dep)
            if d:
                res[(orig.upper(), dest.upper(), int(h))] = d
        return res

    def get_bg_slot_last_checks(self) -> dict[tuple[str, str, date], float]:
        """Возвращает {(origin, destination, depart_date): last_checked_at} из таблицы слотов."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, depart, last_checked_at FROM bg_collect_slots "
                "WHERE last_checked_at IS NOT NULL"
            ).fetchall()
        res: dict[tuple[str, str, date], float] = {}
        for orig, dest, dep, lca in rows:
            d = _normalize_date(dep)
            if d and lca is not None:
                res[(orig.upper(), dest.upper(), d)] = float(lca)
        return res

    def set_bg_slot(
        self,
        origin: str,
        destination: str,
        horizon: int,
        depart: date,
        last_checked_at: float | None = None,
    ) -> None:
        """Сохраняет или обновляет слот в БД."""
        with self._connect() as db:
            row = db.execute(
                "SELECT depart, last_checked_at FROM bg_collect_slots "
                "WHERE origin = ? AND destination = ? AND horizon = ?",
                (origin.upper(), destination.upper(), int(horizon)),
            ).fetchone()
            if row is not None:
                old_dep, old_lca = row
                if old_dep == depart.isoformat():
                    lca = last_checked_at if last_checked_at is not None else old_lca
                    db.execute(
                        "UPDATE bg_collect_slots SET last_checked_at = ? "
                        "WHERE origin = ? AND destination = ? AND horizon = ?",
                        (lca, origin.upper(), destination.upper(), int(horizon)),
                    )
                    return
            db.execute(
                "INSERT INTO bg_collect_slots (origin, destination, horizon, depart, last_checked_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(origin, destination, horizon) DO UPDATE SET "
                "depart = excluded.depart, "
                "last_checked_at = excluded.last_checked_at, adults = 1, return_date = NULL",
                (origin.upper(), destination.upper(), int(horizon), depart.isoformat(), last_checked_at),
            )

    @staticmethod
    def _bg_attempts(db: sqlite3.Connection, day: date) -> int:
        """При первом запуске после обновления учитываем уже проверенные сегодня пары."""
        row = db.execute("SELECT attempts FROM bg_collect_daily WHERE day = ?", (day.isoformat(),)).fetchone()
        if row:
            return int(row[0])
        return db.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT origin, destination, depart FROM bg_collect_slots "
            "WHERE date(last_checked_at, 'unixepoch', 'localtime') = ?)", (day.isoformat(),),
        ).fetchone()[0]

    def bg_attempts(self, day: date) -> int:
        with self._connect() as db:
            return self._bg_attempts(db, day)

    def mark_bg_slot_checked(
        self,
        origin: str,
        destination: str,
        depart: date | datetime | str,
        checked_at: float | None = None,
        *,
        adults: int = 1,
        return_date: date | None = None,
        day: date | None = None,
        budget: int | None = None,
        recheck_seconds: float = 0.0,
    ) -> int | None:
        """Закрепляем состав поездки и расходуем одну попытку до обращения к продавцам."""
        dep_d = _normalize_date(depart)
        if not dep_d:
            return None
        now_ts = time.time() if checked_at is None else float(checked_at)
        used = None
        with self._connect() as db:
            if day is not None and budget is not None:
                db.execute("BEGIN IMMEDIATE")
                used = self._bg_attempts(db, day)
                if used >= budget:
                    return None
                # Пока выбирали кандидата, его уже мог забрать другой экземпляр бота.
                if db.execute(
                    "SELECT 1 FROM bg_collect_slots WHERE origin = ? AND destination = ? AND depart = ? "
                    "AND last_checked_at > ? LIMIT 1",
                    (origin.upper(), destination.upper(), dep_d.isoformat(), now_ts - recheck_seconds),
                ).fetchone():
                    return None
            updated = db.execute(
                "UPDATE bg_collect_slots SET last_checked_at = ?, adults = ?, return_date = ? "
                "WHERE origin = ? AND destination = ? AND depart = ?",
                (now_ts, adults, return_date.isoformat() if return_date else None,
                 origin.upper(), destination.upper(), dep_d.isoformat()),
            )
            if not updated.rowcount:
                return None
            if used is not None:
                used += 1
                db.execute("INSERT OR REPLACE INTO bg_collect_daily VALUES (?, ?)", (day.isoformat(), used))
        return used

    def get_bg_routes(
        self,
        top_routes: int = 12,
        seed_routes: list[str] | list[tuple[str, str]] | None = None,
        now: float | None = None,
    ) -> list[tuple[str, str]]:
        """Возвращает уникальные маршруты: популярные за 30 дней + seed-маршруты в обе стороны."""
        now_ts = time.time() if now is None else float(now)
        routes: list[tuple[str, str]] = []
        seen = set()

        if top_routes > 0:
            try:
                pop_routes = self.popular_routes(limit=top_routes, days=30, now=now_ts)
            except Exception:
                pop_routes = []
            for orig, dest, _ in pop_routes:
                pair = (orig.upper(), dest.upper())
                if pair not in seen:
                    seen.add(pair)
                    routes.append(pair)

        seeds = parse_seed_routes(seed_routes)
        for pair in seeds:
            if pair not in seen:
                seen.add(pair)
                routes.append(pair)

        return routes

    def sync_bg_slots(
        self,
        today: date | datetime | str | None = None,
        top_routes: int = 12,
        seed_routes: list[str] | list[tuple[str, str]] | None = None,
        horizons_days: list[int] | None = None,
        slots: dict[tuple[str, str, int], date] | None = None,
        now: float | None = None,
    ) -> list[tuple[str, str, date]]:
        """Синхронизирует слоты в БД и возвращает список активных пар (orig, dest, depart_date)."""
        now_ts = time.time() if now is None else float(now)
        if today is None:
            today_date = datetime.fromtimestamp(now_ts).date() if now is not None else date.today()
        else:
            today_date = _normalize_date(today)
            if today_date is None:
                today_date = date.today()

        if horizons_days is None:
            horizons = DEFAULT_BG_HORIZONS_DAYS
        else:
            horizons = [int(h) for h in horizons_days]

        routes = self.get_bg_routes(top_routes=top_routes, seed_routes=seed_routes, now=now_ts)
        if not routes:
            return []

        # Загружаем существующие слоты из БД
        db_slots = self.get_bg_slots()

        # Если передан внешний словарь слотов, синхронизируем с ним
        target_slots = slots if slots is not None else {}
        for k, v in db_slots.items():
            if k not in target_slots:
                target_slots[k] = v

        active_pairs: list[tuple[str, str, date]] = []
        seen_pairs: set[tuple[str, str, date]] = set()

        for orig, dest in routes:
            for h in horizons:
                key = (orig, dest, h)
                cur_date = target_slots.get(key)
                if cur_date is None or cur_date < today_date:
                    cur_date = today_date + timedelta(days=h)
                if db_slots.get(key) != cur_date:
                    self.set_bg_slot(orig, dest, h, cur_date)
                target_slots[key] = cur_date
                pair = (orig, dest, cur_date)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    active_pairs.append(pair)

        return active_pairs

    def collect_slot_candidates(
        self,
        limit: int = 5,
        today: date | datetime | str | None = None,
        now: float | None = None,
        recheck_seconds: float = 24 * 3600,
        top_routes: int = 12,
        seed_routes: list[str] | list[tuple[str, str]] | None = None,
        horizons_days: list[int] | None = None,
        slots: dict[tuple[str, str, int], date] | None = None,
        last_checked: dict[tuple[str, str, date], float] | None = None,
        mixed_trips: bool = False,
    ) -> list[Query]:
        """Кандидаты для фонового сбора по фиксированным слотам (маршрут, горизонт)."""
        if limit <= 0:
            return []

        now_ts = time.time() if now is None else float(now)
        if today is None:
            today_date = datetime.fromtimestamp(now_ts).date() if now is not None else date.today()
        else:
            today_date = _normalize_date(today)
            if today_date is None:
                today_date = date.today()

        target_slots = slots if slots is not None else {}
        active_pairs = self.sync_bg_slots(
            today=today_date,
            top_routes=top_routes,
            seed_routes=seed_routes,
            horizons_days=horizons_days,
            slots=target_slots,
            now=now_ts,
        )
        if not active_pairs:
            return []

        # Разные группы и даты возврата должны иметь независимые часы повтора.
        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, depart, adults, return_date, MAX(observed_at) "
                "FROM price_history WHERE depart >= ? AND currency = 'RUB' "
                "GROUP BY origin, destination, depart, adults, return_date",
                (today_date.isoformat(),),
            ).fetchall()
            slots_checked = db.execute(
                "SELECT origin, destination, depart, adults, return_date, last_checked_at "
                "FROM bg_collect_slots WHERE depart >= ? AND last_checked_at IS NOT NULL "
                "ORDER BY last_checked_at", (today_date.isoformat(),),
            ).fetchall()

        last_seen = {Query(o.upper(), d.upper(), dep): ts for (o, d, dep), ts in (last_checked or {}).items()
                     if ts is not None}
        for origin, destination, dep, adults, ret, ts in rows:
            q = Query(origin.upper(), destination.upper(), date.fromisoformat(dep),
                      adults=adults, return_date=_normalize_date(ret))
            last_seen[q] = max(last_seen.get(q, 0), ts)
        fixed = {}
        for origin, destination, dep, adults, ret, ts in slots_checked:
            q = Query(origin.upper(), destination.upper(), date.fromisoformat(dep),
                      adults=adults, return_date=_normalize_date(ret))
            fixed[q.origin, q.destination, q.depart] = q
            last_seen[q] = max(last_seen.get(q, 0), ts)

        horizons = DEFAULT_BG_HORIZONS_DAYS if horizons_days is None else horizons_days
        routes = sorted({(o, d) for o, d, _ in active_pairs})
        rank = {route: i for i, route in enumerate(routes)}
        candidates = []
        for orig, dest, dep in active_pairs:
            # При совпадении дат продолжаем начатую серию, с приоритетом ближнего слота.
            horizon = min(h for h in horizons if target_slots.get((orig, dest, h)) == dep)
            q = fixed.get((orig, dest, dep))
            if q is None:
                q = Query(orig, dest, dep)
                if mixed_trips and horizon > 0:
                    q = self._new_bg_query(q, horizon, rank[orig, dest])
            checked = last_seen.get(q, 0.0)
            if checked > 0 and now_ts - checked < recheck_seconds:
                continue
            lead = (dep - today_date).days
            # При загруженной очереди не оставляем дальние вылеты без наблюдений.
            # На следующий день новый дальний слот встаёт в общую очередь. Повторный
            # опрос получает тот же приоритет после шести часов просрочки.
            overdue = now_ts - checked >= recheck_seconds + 6 * 3600 if checked else lead < horizon
            low_priority = horizon > 90 and not (mixed_trips and overdue)
            candidates.append(((low_priority, checked, lead, orig, dest), q))

        candidates.sort(key=lambda item: item[0])
        return [q for _, q in candidates[:limit]]

    @staticmethod
    def _new_bg_query(q: Query, horizon: int, rank: int) -> Query:
        """У каждого вылета один состав поездки. При замене слота смещаем выбор на один."""
        # Половина поисков по-прежнему в одну сторону для одного пассажира.
        # Индекс маршрута распределяет типы внутри каждого горизонта.
        profiles = (
            (1, 0), (1, 7), (1, 0), (2, 0), (1, 0), (2, 7),
            (1, 0), (3, 0), (1, 0), (1, 3), (1, 0), (3, 7),
        )
        cycle = q.depart.toordinal() // (horizon + 1)
        adults, nights = profiles[(rank + horizon + cycle) % len(profiles)]
        return Query(q.origin, q.destination, q.depart, adults=adults,
                     return_date=q.depart + timedelta(days=nights) if nights else None)

    def collect_candidates(
        self,
        limit: int = 5,
        today: date | datetime | str | None = None,
        now: float | None = None,
        recheck_seconds: float = 6 * 3600,
        seen_days: int = 14,
        use_slots: bool = False,
        **slot_kwargs,
    ) -> list[Query]:
        """Кандидаты для фонового сбора цен: популярные маршруты за seen_days с depart >= today."""
        if use_slots:
            return self.collect_slot_candidates(
                limit=limit,
                today=today,
                now=now,
                recheck_seconds=recheck_seconds,
                **slot_kwargs,
            )
        if limit <= 0 or seen_days <= 0:
            return []

        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - float(seen_days) * 86400.0

        if today is None:
            today_date = datetime.fromtimestamp(now_ts).date() if now is not None else date.today()
        else:
            today_date = _normalize_date(today)
            if today_date is None:
                today_date = date.today()

        with self._connect() as db:
            rows = db.execute(
                "SELECT origin, destination, depart, COALESCE(return_date, ''), adults, search_id, observed_at "
                "FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ?",
                (since_ts, now_ts),
            ).fetchall()

        if not rows:
            return []

        routes: dict[tuple, dict] = {}
        for orig, dest, dep, ret, adults, s_id, obs_at in rows:
            dep_date = _normalize_date(dep)
            if dep_date is None or dep_date < today_date:
                continue

            ret_date = _normalize_date(ret) if ret else None
            key = (orig, dest, dep_date, ret_date, int(adults))
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"

            if key not in routes:
                routes[key] = {
                    "origin": orig,
                    "destination": dest,
                    "depart": dep_date,
                    "return_date": ret_date,
                    "adults": int(adults),
                    "samples": {sample_key},
                    "last_observed_at": float(obs_at),
                }
            else:
                routes[key]["samples"].add(sample_key)
                if float(obs_at) > routes[key]["last_observed_at"]:
                    routes[key]["last_observed_at"] = float(obs_at)

        candidates: list[dict] = []
        for r in routes.values():
            if (now_ts - r["last_observed_at"]) < float(recheck_seconds):
                continue
            candidates.append(r)

        candidates.sort(
            key=lambda c: (
                -len(c["samples"]),
                c["last_observed_at"],
                c["origin"],
                c["destination"],
                c["depart"],
                c["return_date"].isoformat() if c["return_date"] else "",
                c["adults"],
            )
        )

        return [
            Query(
                origin=c["origin"],
                destination=c["destination"],
                depart=c["depart"],
                adults=c["adults"],
                currency="RUB",
                return_date=c["return_date"],
            )
            for c in candidates[:limit]
        ]

    def count_searches_since(self, ts: float) -> int:
        """Число различных замеров (search_id или минута) в price_history с observed_at >= ts."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT search_id, observed_at FROM price_history WHERE observed_at >= ?",
                (float(ts),),
            ).fetchall()
        samples: set[str] = set()
        for s_id, obs_at in rows:
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            samples.add(sample_key)
        return len(samples)

    def table_stats(self) -> dict[str, object]:
        """Числа строк и даты первой/последней записи в history.sqlite."""
        with self._connect() as db:
            ph_row = db.execute(
                "SELECT COUNT(*), MIN(observed_at), MAX(observed_at) FROM price_history"
            ).fetchone()
            ph_cnt = int(ph_row[0]) if ph_row and ph_row[0] is not None else 0
            earliest_ts = float(ph_row[1]) if ph_row and ph_row[1] is not None else None
            latest_ts = float(ph_row[2]) if ph_row and ph_row[2] is not None else None

            rd_row = db.execute("SELECT COUNT(*) FROM route_daily").fetchone()
            rd_cnt = int(rd_row[0]) if rd_row and rd_row[0] is not None else 0

            hb_row = db.execute("SELECT COUNT(*) FROM scheduler_heartbeat").fetchone()
            hb_cnt = int(hb_row[0]) if hb_row and hb_row[0] is not None else 0

        earliest_date = datetime.fromtimestamp(earliest_ts).date() if earliest_ts is not None else None
        latest_date = datetime.fromtimestamp(latest_ts).date() if latest_ts is not None else None

        return {
            "price_history": ph_cnt,
            "route_daily": rd_cnt,
            "scheduler_heartbeat": hb_cnt,
            "earliest_ts": earliest_ts,
            "latest_ts": latest_ts,
            "earliest_date": earliest_date,
            "latest_date": latest_date,
        }

    def rows_since(self, ts: float) -> int:
        """Число строк price_history с observed_at >= ts."""
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM price_history WHERE observed_at >= ?",
                (float(ts),),
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def route_min_price(
        self,
        origin: str,
        destination: str,
        days: int = 7,
        now: float | None = None,
    ) -> int | None:
        """Минимальная цена за последние days дней по направлению origin -> destination."""
        if days <= 0:
            return None
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0
        with self._connect() as db:
            row = db.execute(
                "SELECT MIN(price) FROM price_history "
                "WHERE origin = ? AND destination = ? AND observed_at >= ? AND observed_at <= ?",
                (origin, destination, since_ts, now_ts),
            ).fetchone()
            if row and row[0] is not None:
                return int(row[0])
            return None

    def site_share(
        self,
        days: int = 7,
        now: float | None = None,
    ) -> list[tuple[str, int, int]]:
        """Распределение по сайтам за days дней: [(site, строк, побед)] по убыванию строк."""
        if days <= 0:
            return []
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0
        with self._connect() as db:
            rows = db.execute(
                "SELECT site, price, search_id, observed_at FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ?",
                (since_ts, now_ts),
            ).fetchall()

        if not rows:
            return []

        site_rows: dict[str, int] = {}
        searches: dict[str, dict[str, list[int]]] = {}

        for site, price, s_id, obs_at in rows:
            s_name = str(site)
            site_rows[s_name] = site_rows.get(s_name, 0) + 1
            sample_key = str(s_id) if s_id else f"m_{round(obs_at / 60.0)}"
            if sample_key not in searches:
                searches[sample_key] = {}
            if s_name not in searches[sample_key]:
                searches[sample_key][s_name] = []
            searches[sample_key][s_name].append(int(price))

        wins: dict[str, int] = {}
        for sample_key, site_prices in searches.items():
            all_prices = [p for plist in site_prices.values() for p in plist]
            if not all_prices:
                continue
            best_p = min(all_prices)
            for s_name, plist in site_prices.items():
                if min(plist) == best_p:
                    wins[s_name] = wins.get(s_name, 0) + 1

        result = [
            (s_name, site_rows[s_name], wins.get(s_name, 0))
            for s_name in site_rows
        ]
        result.sort(key=lambda x: (-x[1], -x[2], x[0]))
        return result

    def tickets_overview(
        self,
        days: int = 7,
        now: float | None = None,
    ) -> dict[str, object]:
        """Сводка по билетам за days дней: маршрутов, замеров, багаж, ср. дней до вылета."""
        if days <= 0:
            return {
                "routes_count": 0,
                "searches_count": 0,
                "baggage_with": 0,
                "baggage_without": 0,
                "baggage_unknown": 0,
                "baggage_total": 0,
                "avg_days_to_departure": None,
            }
        now_ts = time.time() if now is None else float(now)
        since_ts = now_ts - days * 86400.0

        with self._connect() as db:
            r_cnt = db.execute(
                "SELECT COUNT(DISTINCT origin || '-' || destination) FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ?",
                (since_ts, now_ts),
            ).fetchone()[0]

            bg_rows = db.execute(
                "SELECT baggage, COUNT(*) FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ? GROUP BY baggage",
                (since_ts, now_ts),
            ).fetchall()

            dep_row = db.execute(
                "SELECT AVG(days_to_departure) FROM price_history "
                "WHERE observed_at >= ? AND observed_at <= ? AND days_to_departure IS NOT NULL",
                (since_ts, now_ts),
            ).fetchone()

        searches_cnt = self.count_searches_since(since_ts)

        bg_with = 0
        bg_without = 0
        bg_unknown = 0
        for bg_val, cnt in bg_rows:
            if bg_val == "with":
                bg_with += int(cnt)
            elif bg_val == "without":
                bg_without += int(cnt)
            else:
                bg_unknown += int(cnt)
        bg_total = bg_with + bg_without + bg_unknown

        avg_days = float(dep_row[0]) if dep_row and dep_row[0] is not None else None

        return {
            "routes_count": int(r_cnt) if r_cnt else 0,
            "searches_count": searches_cnt,
            "baggage_with": bg_with,
            "baggage_without": bg_without,
            "baggage_unknown": bg_unknown,
            "baggage_total": bg_total,
            "avg_days_to_departure": round(avg_days, 1) if avg_days is not None else None,
        }



