"""Google Flights через SerpApi (source: api, без браузера и телефонов).

Используется для живых международных поисков пользователей, чтобы не расходовать
бесплатную квоту на фоновый сбор, подписки и внутренние рейсы РФ.
"""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from ..models import Leg, Offer, Query
from ..places import airports_of, place_country

ENDPOINT = "https://serpapi.com/search.json"
SITE_URL = "https://www.google.com/travel/flights"
_FLIGHT_SPACE = re.compile(r"\s+")


def format_duration(minutes: Any) -> str | None:
    if isinstance(minutes, bool):
        return None
    try:
        m = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return None
    if m <= 0:
        return None
    return f"{m // 60}ч {m % 60:02d}м"


def is_international(q: Query) -> bool:
    """True, если хотя бы один пункт маршрута находится за пределами РФ."""
    orig_cc = (place_country(q.origin.upper()) or "").upper()
    dest_cc = (place_country(q.destination.upper()) or "").upper()
    if orig_cc == "RU" and dest_cc == "RU":
        return False
    return bool(orig_cc or dest_cc)


def airport_ids(code: str) -> str:
    """Преобразует код города (MOW) в список кодов аэропортов для Google Flights (DME,SVO,VKO,ZIA)."""
    clean = code.strip().upper()
    aps = airports_of(clean)
    if aps:
        # SerpApi принимает несколько кодов аэропортов через запятую.
        codes = [a.code for a in aps if a.code]
        if codes:
            return ",".join(codes[:6])
    return clean


def choose_gl(q: Query) -> str:
    """Выбирает код страны `gl` для Google Flights (gl=ru часто отдаёт пустую выдачу)."""
    for code in (q.destination, q.origin):
        cc = (place_country(code.upper()) or "").upper()
        if len(cc) == 2 and cc.isalpha() and cc != "RU":
            return cc.lower()
    return "us"


def fallback_url(q: Query) -> str:
    return f"{SITE_URL}?hl=ru&curr={q.currency.upper()}"


def query_params(q: Query, api_key: str) -> dict[str, str | int]:
    params: dict[str, str | int] = {
        "engine": "google_flights",
        "departure_id": airport_ids(q.origin),
        "arrival_id": airport_ids(q.destination),
        "outbound_date": q.depart.isoformat(),
        "type": 1 if q.return_date is not None else 2,
        "adults": q.adults,
        "currency": q.currency.upper(),
        "hl": "ru",
        "gl": choose_gl(q),
        "sort_by": 2,  # сортировка по возрастанию цены
        "api_key": api_key,
    }
    if q.return_date is not None:
        params["return_date"] = q.return_date.isoformat()
    return params


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if len(s) < 16:
        return None
    try:
        return datetime.fromisoformat(s.replace(" ", "T")[:16])
    except ValueError:
        return None


def _norm_flight_num(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _FLIGHT_SPACE.sub("", value.strip().upper())
    return cleaned or None


def _build_layovers(item: dict[str, Any], segments: list[dict[str, Any]]) -> tuple[list[str] | None, list[list[str]] | None]:
    raw_layovers = item.get("layovers")
    if not isinstance(raw_layovers, list) or not raw_layovers:
        return None, None
    labels: list[str] = []
    times: list[list[str]] = []
    for idx, lo in enumerate(raw_layovers):
        if not isinstance(lo, dict):
            continue
        code = str(lo.get("id") or lo.get("name") or "").strip()
        dur = format_duration(lo.get("duration"))
        if code and dur:
            labels.append(f"{code}, {dur}")
        elif code:
            labels.append(code)
        elif dur:
            labels.append(dur)
        if idx + 1 < len(segments):
            arr_dt = _parse_dt((segments[idx].get("arrival_airport") or {}).get("time"))
            dep_dt = _parse_dt((segments[idx + 1].get("departure_airport") or {}).get("time"))
            if arr_dt and dep_dt:
                times.append([arr_dt.strftime("%Y-%m-%dT%H:%M"), dep_dt.strftime("%Y-%m-%dT%H:%M")])
    return (labels or None), (times if labels and len(times) == len(labels) else None)


def parse_google_flights(payload: dict[str, Any], q: Query) -> tuple[list[Offer], str | None]:
    """Чистая функция разбора JSON ответа SerpApi Google Flights -> (offers, page_url)."""
    if not isinstance(payload, dict):
        raise RuntimeError("API SerpApi вернул некорректный ответ")
    meta = payload.get("search_metadata") if isinstance(payload.get("search_metadata"), dict) else {}
    raw_url = meta.get("google_flights_url")
    page_url = raw_url if isinstance(raw_url, str) and raw_url.startswith("https://") else fallback_url(q)

    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        low = err.lower()
        if "hasn't returned any results" in low or "no results" in low:
            return [], page_url
        raise RuntimeError("API SerpApi вернул ошибку")

    currency = str((payload.get("search_parameters") or {}).get("currency") or q.currency).upper()
    if currency != q.currency.upper():
        return [], page_url

    raw_items: list[dict[str, Any]] = []
    for key in ("best_flights", "other_flights"):
        chunk = payload.get(key)
        if isinstance(chunk, list):
            raw_items.extend(x for x in chunk if isinstance(x, dict))

    offers: list[Offer] = []
    for item in raw_items:
        raw_price = item.get("price")
        if isinstance(raw_price, bool) or raw_price is None:
            continue
        try:
            price = int(round(float(raw_price)))
        except (TypeError, ValueError, OverflowError):
            continue
        if price <= 0:
            continue

        flights = item.get("flights")
        if not isinstance(flights, list) or not flights or not all(isinstance(s, dict) for s in flights):
            continue

        dep_dt = _parse_dt((flights[0].get("departure_airport") or {}).get("time"))
        arr_dt = _parse_dt((flights[-1].get("arrival_airport") or {}).get("time"))
        if not dep_dt or dep_dt.date() != q.depart:
            continue

        airlines: list[str] = []
        flight_nums: list[str] = []
        aircraft: str | None = None
        for seg in flights:
            al = seg.get("airline")
            if isinstance(al, str) and al.strip() and al.strip() not in airlines:
                airlines.append(al.strip())
            fn = _norm_flight_num(seg.get("flight_number"))
            if fn:
                flight_nums.append(fn)
            if aircraft is None and isinstance(seg.get("airplane"), str) and seg["airplane"].strip():
                aircraft = seg["airplane"].strip()

        layovers, layover_times = _build_layovers(item, flights)
        back = Leg() if q.return_date is not None else None

        offers.append(
            Offer(
                site="google_flights",
                price=price,
                currency=currency,
                airline=", ".join(airlines) if airlines else None,
                depart_time=dep_dt.strftime("%H:%M"),
                arrive_time=arr_dt.strftime("%H:%M") if arr_dt else None,
                depart_at=dep_dt.strftime("%Y-%m-%dT%H:%M"),
                arrive_at=arr_dt.strftime("%Y-%m-%dT%H:%M") if arr_dt else None,
                duration=format_duration(item.get("total_duration")),
                transfers=max(0, len(flights) - 1),
                flight_numbers=flight_nums or None,
                aircraft=aircraft,
                layovers=layovers,
                layover_times=layover_times,
                back=back,
                url=page_url,
            )
        )

    offers.sort(key=lambda o: o.price)
    return offers, page_url


async def fetch_google_flights(q: Query, api_key: str) -> tuple[list[Offer], str | None]:
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise RuntimeError("не задан SERPAPI_KEY")
    import httpx

    params = query_params(q, clean_key)
    try:
        async with httpx.AsyncClient(timeout=35) as client:
            r = await client.get(ENDPOINT, params=params)
    except Exception as exc:
        msg = str(exc).replace(clean_key, "[REDACTED]")
        raise RuntimeError(f"сетевая ошибка SerpApi: {msg}") from exc
    if r.status_code == 401:
        raise RuntimeError("ключ SERPAPI_KEY не принят (401)")
    if r.status_code == 429:
        raise RuntimeError("исчерпан лимит запросов SerpApi (429)")
    if r.status_code >= 400:
        raise RuntimeError(f"ошибка HTTP SerpApi ({r.status_code})")
    return parse_google_flights(r.json(), q)
