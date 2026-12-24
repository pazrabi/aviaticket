"""Travelpayouts / Aviasales Data API v3: prices_for_dates.

Это кэш поисков Aviasales за последние ~48 часов, а не живой поиск. Зато нужен только
токен (бесплатно), без браузера и без разбора вёрстки.
Документация: support.travelpayouts.com, статья «Aviasales Data API».
"""
from __future__ import annotations

from datetime import datetime

from ..models import Leg, Offer, Query

ENDPOINT = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
SITE_URL = "https://www.aviasales.ru"


def format_duration(minutes) -> str | None:
    try:
        m = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return None
    if m <= 0:
        return None
    return f"{m // 60}ч {m % 60:02d}м"


def search_url(q: Query, marker: str = "") -> str:
    back = q.return_date.strftime("%d%m") if q.return_date else ""
    url = f"{SITE_URL}/search/{q.origin}{q.depart:%d%m}{q.destination}{back}{q.adults}"
    return f"{url}?marker={marker}" if marker else url


def _local_time(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) < 16:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _matches_location(item: dict, field: str, code: str) -> bool:
    # API может вернуть код города и отдельно код аэропорта из запроса.
    city, airport = item.get(field), item.get(f"{field}_airport")
    return (not city and not airport) or code in (city, airport)


def _transfers(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def parse_prices_for_dates(payload: dict, q: Query, marker: str = "") -> list[Offer]:
    """Чистая функция: JSON ответа -> список Offer (легко тестировать без сети)."""
    if not isinstance(payload, dict) or not payload.get("success", True):
        # Ответ об ошибке не выносим в журнал, в нём могут быть параметры доступа.
        raise RuntimeError("API Travelpayouts вернул ошибку")
    currency = str(payload.get("currency") or q.currency).upper()
    if currency != q.currency.upper():
        return []
    offers: list[Offer] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict) or isinstance(item.get("price"), bool):
            continue
        if not _matches_location(item, "origin", q.origin) or not _matches_location(item, "destination", q.destination):
            continue
        if str(item.get("currency") or currency).upper() != currency:
            continue
        departure = _local_time(item.get("departure_at"))
        if not departure or departure.date() != q.depart:
            continue
        back = None
        if q.return_date is not None:
            returning = _local_time(item.get("return_at"))
            if not returning or returning.date() != q.return_date:
                continue
            back = Leg(
                depart_at=returning.isoformat(), depart_time=returning.strftime("%H:%M"),
                transfers=_transfers(item.get("return_transfers")),
                duration=format_duration(item.get("duration_back")),
            )
        elif item.get("return_at"):
            continue
        try:
            price = int(float(item["price"])) * q.adults
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if price <= 0:
            continue
        link = item.get("link")
        url = f"{SITE_URL}{link}" if isinstance(link, str) and link.startswith("/") else search_url(q, marker)
        if marker and "marker=" not in url:
            url += ("&" if "?" in url else "?") + f"marker={marker}"
        offers.append(
            Offer(
                site="aviasales (кэш)",
                price=price,
                currency=currency,
                airline=item.get("airline") if isinstance(item.get("airline"), str) else None,
                depart_time=departure.strftime("%H:%M"),
                depart_at=departure.isoformat(),
                duration=format_duration(item.get("duration_to") if back else item.get("duration")),
                transfers=_transfers(item.get("transfers")),
                back=back,
                url=url,
            )
        )
    offers.sort(key=lambda o: o.price)
    return offers


def query_params(q: Query, limit: int = 10) -> dict[str, str | int]:
    """Параметры prices_for_dates. Туда-обратно (П32) — return_at и one_way=false: ответ того же вида,
    его разбирает та же parse_prices_for_dates (цена — за всю поездку). В одну сторону — как было."""
    params: dict[str, str | int] = {
        "origin": q.origin,
        "destination": q.destination,
        "departure_at": q.depart.isoformat(),
        "one_way": "true",
        "sorting": "price",
        "currency": q.currency.lower(),
        "limit": limit,
        "page": 1,
    }
    if q.return_date is None:
        return params
    return {**params, "one_way": "false", "return_at": q.return_date.isoformat()}


async def fetch_travelpayouts(q: Query, token: str, marker: str = "", limit: int = 10) -> list[Offer]:
    if not token:
        raise RuntimeError("не задан TP_TOKEN (токен из кабинета Travelpayouts, раздел API)")
    import httpx  # лениво: чистый разбор ответа не требует сети и httpx

    params = query_params(q, limit)
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(ENDPOINT, params=params, headers={"X-Access-Token": token})
    if r.status_code == 401:
        raise RuntimeError("токен Travelpayouts не принят (401)")
    r.raise_for_status()
    return parse_prices_for_dates(r.json(), q, marker)
