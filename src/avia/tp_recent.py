"""Цены Aviasales с известным временем находки. Не являются результатами живого поиска."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import httpx

from .models import Query

ENDPOINT = "https://api.travelpayouts.com/aviasales/v3/get_latest_prices"
PREVIEW_AGE = timedelta(minutes=5)
FEATURE_AGE = timedelta(hours=48)


@dataclass(frozen=True)
class Observation:
    query: Query
    price: int
    found_at: datetime
    received_at: datetime
    expires_at: datetime | None = None

    def deadline(self, max_age: timedelta) -> datetime:
        end = self.found_at + max_age
        return min(end, self.expires_at) if self.expires_at else end

    def usable_at(self, now: datetime, max_age: timedelta) -> bool:
        # Нельзя приписывать прогнозу сведения, которые стали нам известны позже.
        return self.found_at <= self.received_at <= now < self.deadline(max_age)


def supported(q: Query) -> bool:
    return (
        q.currency == "RUB" and type(q.adults) is int and q.adults == 1
        and all(isinstance(s, str) and re.fullmatch("[A-Z]{3}", s) for s in (q.origin, q.destination))
        and q.origin != q.destination and type(q.depart) is date
        and (q.return_date is None or (type(q.return_date) is date and q.return_date > q.depart))
    )


def query_params(q: Query) -> dict[str, str | int]:
    if not supported(q):
        raise ValueError("Для этого запроса нет сопоставимой цены")
    params: dict[str, str | int] = {
        "origin": q.origin, "destination": q.destination, "currency": "rub", "market": "ru",
        "period_type": "day", "beginning_of_period": q.depart.isoformat(),
        "one_way": "false" if q.return_date else "true", "trip_class": 0,
        "show_to_affiliates": "true", "sorting": "price", "page": 1,
    }
    if q.return_date:
        params["trip_duration"] = (q.return_date - q.depart).days
    return params


def _instant(value: object) -> datetime | None:
    # Дата без времени или время без смещения не задают возраст в секундах.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:0\d|1[0-3]):[0-5]\d|[+-]14:00)", value
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _flight_boundary(value: object, expected: date) -> datetime | None:
    # В документации бывает только местная дата вылета, в ответах также бывает полное время.
    # Без него перестаём показывать цену, как только в любом часовом поясе начнётся этот день.
    if value == expected.isoformat():
        return datetime.combine(expected, time.min, tzinfo=timezone(timedelta(hours=14)))
    instant = _instant(value)
    return instant if instant and instant.date() == expected else None


def _read(row: dict, q: Query, received: datetime) -> Observation | None:
    if row.get("origin") != q.origin or row.get("destination") != q.destination:
        return None
    if row.get("show_to_affiliates") is not True or row.get("actual") is not True:
        return None
    if type(row.get("trip_class")) is not int or row["trip_class"] != 0:
        return None
    if str(row.get("currency", "RUB")).upper() != "RUB":
        return None
    price = row.get("value")
    if type(price) not in (int, float) or not 0 < price < 2**63 or price != int(price):
        return None
    # У day бывают соседние даты. Сначала сверяем местную дату аэропорта, без перевода в UTC.
    out = _flight_boundary(row.get("depart_date"), q.depart)
    if out is None or out <= received:
        return None
    if q.return_date is not None:
        back = _flight_boundary(row.get("return_date"), q.return_date)
        if back is None or back <= out:
            return None
    elif row.get("return_date") not in (None, ""):
        return None
    found = _instant(row.get("found_at"))
    if found is None or found > received or received - found >= FEATURE_AGE:
        return None
    expires = out
    if "expires_at" in row:
        bound = _instant(row["expires_at"])
        if bound is None or bound <= received:
            return None
        expires = min(out, bound)
    return Observation(q, int(price), found.astimezone(timezone.utc), received, expires.astimezone(timezone.utc))


def parse_response(payload: Any, q: Query, received: datetime) -> list[Observation]:
    if received.utcoffset() is None:
        raise ValueError("Нужно время получения с часовым поясом")
    if not supported(q) or not isinstance(payload, dict) or payload.get("success") is not True:
        return []
    if str(payload.get("currency", "RUB")).upper() != "RUB" or not isinstance(payload.get("data"), list):
        return []
    result = []
    for row in payload["data"]:
        if isinstance(row, dict):
            try:
                observation = _read(row, q, received.astimezone(timezone.utc))
            except (ValueError, OverflowError):
                continue
            if observation is not None:
                result.append(observation)
    return result


async def fetch(q: Query, token: str) -> list[Observation]:
    if not token or not supported(q):
        return []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
        response = await client.get(ENDPOINT, params=query_params(q), headers={"X-Access-Token": token})
        response.raise_for_status()
        return parse_response(response.json(), q, datetime.now(timezone.utc))


async def fetch_with_neighbors(
    q: Query,
    token: str,
    *,
    max_delta_days: int = 3,
) -> tuple[list[Observation], list[Observation]]:
    """Возвращает точные и соседние (±max_delta_days) наблюдения из одного запроса API."""
    if not token or not supported(q):
        return [], []
    received = datetime.now(timezone.utc)
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
        response = await client.get(ENDPOINT, params=query_params(q), headers={"X-Access-Token": token})
        response.raise_for_status()
        payload = response.json()
    return parse_response(payload, q, received), parse_neighbors(payload, q, received, max_delta_days=max_delta_days)


def freshest_price(items: list[Observation], now: datetime) -> Observation | None:
    return min((o for o in items if o.usable_at(now, PREVIEW_AGE)),
               key=lambda o: (o.price, -o.found_at.timestamp()), default=None)


def parse_neighbors(
    payload: Any,
    q: Query,
    received: datetime,
    *,
    max_delta_days: int = 3,
) -> list[Observation]:
    """Бесплатно извлекает соседние даты вылета (±max_delta_days) из ответа get_latest_prices."""
    if received.utcoffset() is None:
        raise ValueError("Нужно время получения с часовым поясом")
    if not supported(q) or not isinstance(payload, dict) or payload.get("success") is not True:
        return []
    if str(payload.get("currency", "RUB")).upper() != "RUB" or not isinstance(payload.get("data"), list):
        return []
    utc_received = received.astimezone(timezone.utc)
    result: list[Observation] = []
    for row in payload["data"]:
        if not isinstance(row, dict):
            continue
        raw_depart = row.get("depart_date")
        if not isinstance(raw_depart, str) or len(raw_depart) < 10:
            continue
        try:
            dep_date = date.fromisoformat(raw_depart[:10])
        except ValueError:
            continue
        delta = abs((dep_date - q.depart).days)
        if delta == 0 or delta > max_delta_days:
            continue
        ret_date: date | None = None
        if q.return_date is not None:
            stay_days = (q.return_date - q.depart).days
            ret_date = dep_date + timedelta(days=stay_days)
        neighbor_q = Query(q.origin, q.destination, dep_date, adults=q.adults, return_date=ret_date)
        try:
            obs = _read(row, neighbor_q, utc_received)
        except (ValueError, OverflowError):
            continue
        if obs is not None:
            result.append(obs)
    return result


def neighbor_price_ratio(target_price: int, neighbors: list[Observation]) -> float | None:
    """Отношение текущей цены к медиане цен на соседних датах (<1 — дата дешевле соседей)."""
    if target_price <= 0 or not neighbors:
        return None
    prices = sorted(o.price for o in neighbors if o.price > 0)
    if not prices:
        return None
    mid = len(prices) // 2
    med = prices[mid] if len(prices) % 2 == 1 else (prices[mid - 1] + prices[mid]) / 2.0
    return (target_price / med) if med > 0 else None
