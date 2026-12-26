"""Парсер живой выдачи Яндекс Путешествий (travel.yandex.ru) по XHR/JSON-ответам /api/avia/search/results.

Схема данных API Яндекс Путешествий (/api/avia/search/results):
---------------------------------------------------------------
Страница опрашивает API порциями GET https://travel.yandex.ru/api/avia/search/results?qid=...&cont=0|1|2...
Каждая порция содержит:
1. `reference`:
   - `flights`: список перелётов `[{key, number, company, aviaCompany, from, to, departure:{local, offset, tzname}, arrival:{...}, companyTariff, ...}]`;
   - `companies`: список компаний `[{id, title, ...}]`;
   - `aviaCompanies`: список авиакомпаний `[{id, title, costType, baggageRules, ...}]`;
   - `companyTariffs`: справочник тарифов компании `[{id, baggageAllowed, carryon, baggageNorm, carryonNorm}]`;
   - `stations`: справочник станций и аэропортов;
   - `partners`: справочник партнёров `[{id, code, title, ...}]`.
2. `variants`:
   - `fares`: список тарифов `[{route: [[рейсы_туда], [рейсы_обратно]], prices: [...], hybrid}]`.
     `route[0]` содержит ключи рейсов outbound-маршрута. Число пересадок = len(route[0]) - 1.
3. `cont`: маркер продолжения пагинации (число 1, 2, ... на промежуточных ответах, null/None на финальном).
4. `progress`: прогресс опроса партнёров `{'current': 4, 'all': 20}`.
5. `partners`: статусы опроса партнёров `{'done' | 'querying'}`.

Цена и пассажиры:
-----------------
Поиск выполняется с параметром adult_seats=1 (и 0 детей/младенцев). Поле `tariff.value` в объекте
цены предложения партнёра отражает итоговую стоимость билета для запрошенного числа пассажиров
(в рублях, валюта 'RUR', приводится к общему стандарту 'RUB'). Дополнительного умножения
на query.adults не требуется.

Нормы багажа:
-------------
Формат строки нормы багажа в `price.baggage[0]` представляет собой строковый код вида:
`<мест_багажа><тип><мест_ручной_клади><тип><норма_веса><тип>`, например:
- '0d1d15d' — 0 мест зарегистрированного багажа, 1 место ручной клади (норма 15 кг);
- '0p0p0p' — 0 мест багажа и 0 мест ручной клади;
- '1p1p23p' — 1 место багажа (до 23 кг), 1 место ручной клади;
- '1p1pN' — 1 место багажа без явного лимита веса.
Багаж должен быть включён на всех сегментах в обоих направлениях. При отсутствии кодов
проверяем companyTariffs каждого рейса. Неизвестные условия отмечаем отдельно.

Дедупликация тарифов и порций:
------------------------------
Повторные идентичные ответы пропускаем. Из всех остальных порций выбираем для каждого
маршрута отдельные минимумы с багажом, без него и без данных о багаже. Если у порции
с теми же маршрутами изменились тарифы, учитываем и её.

Эмпирический признак полноты выдачи (results_complete):
------------------------------------------------------
Выдача считается завершённой (`results_complete(snapshot) == True`), если среди ответов
'/api/avia/search/results' есть чанк, содержащий справочник или варианты (не пустой ответ и не ошибка),
с `cont` равным null (или отсутствующим) и `progress.current == progress.all` (если блок `progress` присутствует).
Иначе False.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from functools import lru_cache
import json
import logging
import re
from typing import Any

from ..collector import Snapshot
from ..config import offer_date_from_page_enabled
from ..models import Leg, Offer, Query
from ..offers import compute_offer_id
from . import ParsedOffers, register_parser
from .page_dates import ru_day_month
from .travelpayouts import format_duration

logger = logging.getLogger(__name__)

_BAGGAGE_PIECES_RE = re.compile(r"(\d+)[pd]\d+[pd](?:\d+[pd]|N)")
_CARRY_ON_PIECES_RE = re.compile(r"^\d+[a-zA-Z](\d+)")
_Route = tuple[tuple[str, ...], ...]


@lru_cache(maxsize=128)
def _code_includes_baggage(code: str) -> bool | None:
    match = _BAGGAGE_PIECES_RE.fullmatch(code)
    return bool(match[1].lstrip("0")) if match else None


def _baggage_label(
    price: dict[str, Any],
    route: _Route,
    flights: dict[str, Any],
    company_tariffs: dict[str, dict[str, Any]],
) -> str | None:
    """Багаж включён в стоимость поездки, только если он есть на каждом рейсе."""
    data = price.get("baggage")
    if data is None or data == [] or data == [[], []] or data == [[]]:
        # У пустой нормы нет условий по сегментам. Проверяем справочник всех рейсов.
        unknown = False
        for leg in route:
            for key in leg:
                tariff_id = flights.get(key, {}).get("companyTariff")
                tariff = company_tariffs.get(str(tariff_id)) if type(tariff_id) in (str, int) else None
                allowed = tariff.get("baggageAllowed") if tariff else None
                if allowed is False:
                    return "без багажа"
                if allowed is not True:
                    unknown = True
        return None if unknown else "с багажом"

    if not isinstance(data, list):
        return None
    unknown = False
    for i, leg in enumerate(route):
        codes = data[i] if i < len(data) else None
        if not isinstance(codes, list) or len(codes) > len(leg):
            unknown = True
            continue
        if len(codes) < len(leg):
            # Пропуски не отменяют явный ноль на другом перелёте.
            unknown = True
        for code in codes:
            allowed = _code_includes_baggage(code) if isinstance(code, str) else None
            if allowed is False:
                return "без багажа"
            if allowed is None:
                unknown = True
    return None if unknown else "с багажом"


def _get_carry_on(best_price: dict[str, Any]) -> str | None:
    """Определяет наличие ручной клади по второй цифре кода baggage первого рейса."""
    baggage_data = best_price.get("baggage")
    if (
        isinstance(baggage_data, list)
        and len(baggage_data) > 0
        and isinstance(baggage_data[0], list)
        and baggage_data[0]
    ):
        first_code = baggage_data[0][0]
        if isinstance(first_code, str):
            m = _CARRY_ON_PIECES_RE.match(first_code)
            if m:
                try:
                    cnt = int(m.group(1))
                    return "ручная кладь есть" if cnt > 0 else "ручная кладь нет"
                except (ValueError, TypeError):
                    return None
    return None


def _format_iso_datetime(dt_str: str | None) -> str | None:
    """Преобразует строку даты/времени в формат ISO 'YYYY-MM-DDTHH:MM'."""
    if not dt_str or not isinstance(dt_str, str):
        return None
    cleaned = dt_str.strip()
    if not cleaned:
        return None
    if " " in cleaned:
        cleaned = cleaned.replace(" ", "T", 1)
    if "T" in cleaned:
        parts = cleaned.split("T", 1)
        date_part = parts[0]
        time_part = parts[1][:5]
        if len(date_part) == 10 and len(time_part) == 5:
            return f"{date_part}T{time_part}"
    return cleaned[:16] if len(cleaned) >= 16 else cleaned


def _format_layover_time(diff_sec: float | int) -> str:
    """Форматирует длительность пересадки вида '2 ч 10 мин', '16 ч' или '45 мин'."""
    if diff_sec <= 0:
        return "0 мин"
    diff_min = int(round(diff_sec / 60))
    h = diff_min // 60
    m = diff_min % 60
    if h > 0 and m > 0:
        return f"{h} ч {m} мин"
    if h > 0:
        return f"{h} ч"
    return f"{m} мин"


def _extract_time(dt_str: Any) -> str | None:
    """Извлекает время в формате HH:MM из строки даты/времени без пересчёта часовых поясов."""
    if not dt_str or not isinstance(dt_str, str):
        return None
    for sep in ("T", " "):
        if sep in dt_str:
            parts = dt_str.split(sep, 1)
            if len(parts) > 1 and len(parts[1]) >= 5 and ":" in parts[1][:5]:
                return parts[1][:5]
    return dt_str[:5] if len(dt_str) >= 5 and ":" in dt_str else None


def _calculate_duration(dep_dict: Any, arr_dict: Any) -> str | None:
    """Вычисляет длительность перелёта как разность абсолютных моментов (local минус offset минут)."""
    if not isinstance(dep_dict, dict) or not isinstance(arr_dict, dict):
        return None
    dep_local = dep_dict.get("local")
    arr_local = arr_dict.get("local")
    dep_offset = dep_dict.get("offset")
    arr_offset = arr_dict.get("offset")

    if not isinstance(dep_local, str) or not isinstance(arr_local, str):
        return None
    if (
        not isinstance(dep_offset, (int, float))
        or isinstance(dep_offset, bool)
        or not isinstance(arr_offset, (int, float))
        or isinstance(arr_offset, bool)
    ):
        return None

    try:
        dep_dt = datetime.fromisoformat(dep_local).replace(
            tzinfo=timezone(timedelta(minutes=int(dep_offset)))
        )
        arr_dt = datetime.fromisoformat(arr_local).replace(
            tzinfo=timezone(timedelta(minutes=int(arr_offset)))
        )
    except (ValueError, TypeError):
        return None

    diff_sec = (arr_dt - dep_dt).total_seconds()
    if diff_sec <= 0:
        return None
    minutes = int(round(diff_sec / 60))
    return format_duration(minutes)


def _get_airline_name(
    flight: dict[str, Any] | None,
    companies: dict[Any, dict[str, Any]],
    avia_companies: dict[Any, dict[str, Any]],
) -> str | None:
    """Возвращает название авиакомпании из справочников companies / aviaCompanies."""
    if not flight or not isinstance(flight, dict):
        return None
    company_id = flight.get("company")
    if company_id is None:
        company_id = flight.get("aviaCompany")
    if company_id is None:
        return None

    comp = companies.get(company_id)
    if isinstance(comp, dict):
        title = comp.get("title")
        if title:
            return str(title)

    ac = avia_companies.get(company_id)
    if isinstance(ac, dict):
        title = ac.get("title")
        if title:
            return str(title)

    return str(company_id)


def _unwrap_payload(payload: Any) -> dict[str, Any] | None:
    """Извлекает корневой словарь ответа (поддерживает как прямой JSON, так и обёртку {'data': ...})."""
    if not isinstance(payload, dict):
        return None
    if "data" in payload and isinstance(payload["data"], dict):
        data_inner = payload["data"]
        if "variants" in data_inner or "reference" in data_inner or "progress" in data_inner:
            return data_inner
    return payload


def results_complete(snapshot: Snapshot | None) -> bool:
    """Проверяет полноту результатов поиска Яндекс Путешествий по снимку сетевых ответов.

    True, если среди ответов '/api/avia/search/results' есть чанк с cont равным
    null/отсутствующим и progress.current == progress.all (если progress есть),
    иначе False.
    Для текстового разбора (без валидного финального JSON) всегда False.
    Если в тексте страницы указан неполный опрос партнёров ('Опрашиваем партнёров: N из M' при N < M),
    выдача считается неполной (False).
    """
    if not snapshot or getattr(snapshot, "blocked", False):
        return False

    text = getattr(snapshot, "text", "") or ""
    if text:
        m = re.search(r"Опрашиваем\s+партн[её]ров:\s*(\d+)\s+из\s+(\d+)", text)
        if m:
            cur, total = int(m.group(1)), int(m.group(2))
            if cur < total:
                return False

    if not snapshot.json_payloads:
        return False

    for url, body in snapshot.json_payloads:
        if "/api/avia/search/results" not in url:
            continue
        try:
            raw_data = json.loads(body)
        except Exception:
            continue
        data = _unwrap_payload(raw_data)
        if not isinstance(data, dict):
            continue

        # Ответ с ошибкой или пустой payload не является завершающим чанком
        if data.get("status") == "error":
            continue
        if "variants" not in data and "reference" not in data:
            continue

        if data.get("cont") is not None:
            continue

        if "progress" in data and data["progress"] is not None:
            progress = data["progress"]
            if isinstance(progress, dict):
                cur = progress.get("current")
                total = progress.get("all")
                if (
                    isinstance(cur, (int, float))
                    and isinstance(total, (int, float))
                    and not isinstance(cur, bool)
                    and not isinstance(total, bool)
                    and cur == total
                ):
                    return True
            continue

        return True

    return False


_PARTNERS_PROGRESS = re.compile(r"Опрашиваем\s+партн[её]ров:\s*(\d+)\s+из\s+(\d+)")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _results_chunk(body: str) -> dict[str, Any] | None:
    """Распознанная порция выдачи (справочник или варианты, не ошибка) или None."""
    try:
        data = _unwrap_payload(json.loads(body))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("status") == "error":
        return None
    if "variants" not in data and "reference" not in data:
        return None
    return data


def results_pending(snapshot: Snapshot | None) -> bool:
    """Явный признак, что выдача ещё грузится: опрос партнёров не закончен.

    True, если выдача не завершена (results_complete False) и последняя порция
    '/api/avia/search/results' распознана (справочник или варианты, не ошибка) и в ней cont не null
    или progress.current < progress.all; без порций — если в тексте «Опрашиваем партнёров: N из M»
    при N < M. Последняя порция не распознана, JSON нет или формат чужой — False:
    это «выдача не распознана», а не «ещё грузится» (в отличие от not results_complete).
    """
    if not snapshot or getattr(snapshot, "blocked", False) or results_complete(snapshot):
        return False

    bodies = [body for url, body in snapshot.json_payloads or [] if "/api/avia/search/results" in url]
    last = _results_chunk(bodies[-1]) if bodies else None
    if bodies and last is None:
        return False

    m = _PARTNERS_PROGRESS.search(getattr(snapshot, "text", "") or "")
    if m and int(m.group(1)) < int(m.group(2)):
        return True
    if last is None:
        return False
    if last.get("cont") is not None:
        return True
    progress = last.get("progress")
    if isinstance(progress, dict):
        cur, total = progress.get("current"), progress.get("all")
        return _is_number(cur) and _is_number(total) and cur < total
    return False


def _parse_leg(
    flight_keys: tuple[str, ...],
    flights_ref: dict[str, Any],
    companies_ref: dict[Any, dict[str, Any]],
    avia_companies_ref: dict[Any, dict[str, Any]],
    stations_ref: dict[Any, dict[str, Any]],
    settlements_ref: dict[Any, dict[str, Any]],
) -> dict[str, Any] | None:
    """Разбирает плечо перелёта (последовательность ключей рейсов) и возвращает словарь атрибутов."""
    if not flight_keys:
        return None
    first_key = flight_keys[0]
    last_key = flight_keys[-1]
    f0 = flights_ref.get(first_key)
    f_last = flights_ref.get(last_key)
    if not f0 or not f_last:
        return None

    airline = _get_airline_name(f0, companies_ref, avia_companies_ref)
    if not airline:
        for k in flight_keys[1:]:
            fl = flights_ref.get(k)
            if fl:
                airline = _get_airline_name(fl, companies_ref, avia_companies_ref)
                if airline:
                    break

    f0_dep = f0.get("departure") if isinstance(f0.get("departure"), dict) else {}
    flast_arr = f_last.get("arrival") if isinstance(f_last.get("arrival"), dict) else {}

    dep_local = f0_dep.get("local")
    arr_local = flast_arr.get("local")

    depart_time = _extract_time(dep_local)
    arrive_time = _extract_time(arr_local)
    duration = _calculate_duration(f0.get("departure"), f_last.get("arrival"))
    transfers = len(flight_keys) - 1

    # Номера рейсов ("FV 6949")
    fn_list: list[str] = []
    for k in flight_keys:
        fl = flights_ref.get(k)
        if isinstance(fl, dict):
            num = fl.get("number")
            if num and isinstance(num, str):
                s_num = num.strip()
                if s_num:
                    fn_list.append(s_num)
    flight_numbers = fn_list if fn_list else None

    # Самолёты
    ac_list: list[str] = []
    for k in flight_keys:
        fl = flights_ref.get(k)
        if isinstance(fl, dict):
            for field in ("aircraft", "tModel", "equipment", "plane"):
                val = fl.get(field)
                if not val:
                    continue
                ac_name = None
                if isinstance(val, dict):
                    ac_name = val.get("title") or val.get("name")
                elif isinstance(val, str):
                    ac_name = val.strip()
                if ac_name and isinstance(ac_name, str) and ac_name not in ac_list:
                    ac_list.append(ac_name)
    aircraft = ", ".join(ac_list) if ac_list else None

    # Пересадки (layovers)
    layover_list: list[str] = []
    layover_times: list[list[str]] = []
    if len(flight_keys) > 1:
        for i in range(len(flight_keys) - 1):
            prev_fl = flights_ref.get(flight_keys[i])
            next_fl = flights_ref.get(flight_keys[i + 1])
            if not prev_fl or not next_fl:
                continue
            arr_st_id = prev_fl.get("to")
            station = stations_ref.get(arr_st_id)
            place = ""
            if station and isinstance(station, dict):
                settle_id = station.get("settlement")
                settle = settlements_ref.get(settle_id) if settle_id is not None else None
                if settle and isinstance(settle, dict) and settle.get("title"):
                    place = str(settle["title"])
                elif station.get("title"):
                    place = str(station["title"])
                elif station.get("code"):
                    place = str(station["code"])
            if not place and arr_st_id is not None:
                place = str(arr_st_id)

            p_arr = prev_fl.get("arrival") if isinstance(prev_fl.get("arrival"), dict) else {}
            n_dep = next_fl.get("departure") if isinstance(next_fl.get("departure"), dict) else {}
            diff_sec = None
            p_loc = p_arr.get("local")
            n_loc = n_dep.get("local")
            p_off = p_arr.get("offset")
            n_off = n_dep.get("offset")
            if (
                isinstance(p_loc, str)
                and isinstance(n_loc, str)
                and isinstance(p_off, (int, float))
                and not isinstance(p_off, bool)
                and isinstance(n_off, (int, float))
                and not isinstance(n_off, bool)
            ):
                try:
                    p_dt = datetime.fromisoformat(p_loc).replace(
                        tzinfo=timezone(timedelta(minutes=int(p_off)))
                    )
                    n_dt = datetime.fromisoformat(n_loc).replace(
                        tzinfo=timezone(timedelta(minutes=int(n_off)))
                    )
                    diff = (n_dt - p_dt).total_seconds()
                    if diff >= 0:
                        diff_sec = diff
                except (ValueError, TypeError):
                    pass

            time_str = _format_layover_time(diff_sec) if diff_sec is not None else ""
            if place or time_str:
                times = [_format_iso_datetime(p_loc), _format_iso_datetime(n_loc)]
                layover_times.append([t for t in times if t] if all(times) else [])
            if place and time_str:
                layover_list.append(f"{place}, {time_str}")
            elif place:
                layover_list.append(place)
            elif time_str:
                layover_list.append(time_str)

    layovers = layover_list if layover_list else None
    depart_at = _format_iso_datetime(dep_local)
    arrive_at = _format_iso_datetime(arr_local)

    return {
        "airline": airline,
        "depart_time": depart_time,
        "arrive_time": arrive_time,
        "duration": duration,
        "transfers": transfers,
        "flight_numbers": flight_numbers,
        "aircraft": aircraft,
        "layovers": layovers,
        "layover_times": layover_times or None,
        "depart_at": depart_at,
        "arrive_at": arrive_at,
    }


_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
_AIRPORT_RE = re.compile(r"^[A-Z]{3}$")
_PRICE_RE = re.compile(r"^\d+₽$")
_BADGE_WORDS = {
    "реклама",
    "лучшая цена",
    "популярный рейс",
    "сначала рекомендуемые",
    "смотреть все",
    "выгодно",
    "быстрее всего",
    "дешевле всего",
    "суперцена",
}


def _is_cabin_luggage_line(s: str) -> bool:
    """Проверяет, содержит ли строка габариты ручной клади (например, '36×30×27 см')."""
    s_l = s.lower()
    return "см" in s_l and bool(re.search(r"\d+\s*[xх×*]\s*\d+", s_l))


def _parse_text_duration(text: str) -> tuple[str | None, int]:
    """Разбирает текстовую длительность перелёта (например, '1 ч 45 м') в формат '1ч 45м' и минуты."""
    cleaned = text.replace("\xa0", " ").strip()
    days_m = re.search(r"(\d+)\s*д", cleaned)
    hours_m = re.search(r"(\d+)\s*ч", cleaned)
    mins_m = re.search(r"(\d+)\s*м", cleaned)
    if not hours_m and not mins_m and not days_m:
        return None, 0
    days = int(days_m.group(1)) if days_m else 0
    hours = int(hours_m.group(1)) if hours_m else 0
    mins = int(mins_m.group(1)) if mins_m else 0
    total_minutes = days * 24 * 60 + hours * 60 + mins
    return format_duration(total_minutes), total_minutes


def _parse_transfers_text(text: str) -> tuple[int | None, list[str] | None]:
    """Разбирает строку пересадок: 'прямой', '1 пересадка', 'пересадка в XXX'."""
    t_clean = text.strip()
    t_lower = t_clean.lower()
    if t_lower in ("прямой", "без пересадок"):
        return 0, None
    m_count = re.fullmatch(r"(\d+)\s+(?:пересадк[иае]?|пересадок)", t_lower)
    if m_count:
        return int(m_count.group(1)), None
    m_city = re.fullmatch(r"пересадка\s+в\s+(.+)", t_clean, re.IGNORECASE)
    if m_city:
        city = m_city.group(1).strip()
        return 1, [city] if city else None
    return None, None


_DATE_LINE_RE = re.compile(r"^\d{1,2}\s+[а-яё]{3,}\.?$", re.IGNORECASE)


def _is_price_line(line: str) -> bool:
    return bool(_PRICE_RE.fullmatch(re.sub(r"\s+", "", line)))


def _read_text_leg(lines: list[str], i: int) -> tuple[dict[str, Any], int] | None:
    """Читает одну ногу перелёта: время вылета, длительность, время прилёта и хвост с аэропортами.

    Возвращает (данные ноги, индекс строки, на которой хвост закончился: следующее время или цена).
    """
    n = len(lines)
    if i + 3 > n - 1 or not _TIME_RE.match(lines[i]):
        return None
    dur_str, dur_minutes = _parse_text_duration(lines[i + 1])
    if not dur_str:
        return None
    m_arr = re.match(r"^(\d{1,2}:\d{2})(?:\s*\+(\d+))?$", lines[i + 2])
    if not m_arr:
        return None
    j = i + 3
    tail: list[str] = []
    while j < n and not _TIME_RE.match(lines[j]) and not _is_price_line(lines[j]):
        tail.append(lines[j])
        j += 1
        if len(tail) > 8:
            return None
    codes = [t for t in tail if _AIRPORT_RE.match(t)]
    if len(codes) < 2:
        return None
    transfers: int | None = None
    layovers: list[str] | None = None
    for t in tail:
        cnt, lay = _parse_transfers_text(t)
        if cnt is not None:
            transfers, layovers = cnt, lay
            break
    if transfers is None:
        transfers = len(codes) - 2
        layovers = codes[1:-1] or None
    return (
        {
            "dep_time": lines[i],
            "arr_time": m_arr.group(1),
            "plus_days": int(m_arr.group(2)) if m_arr.group(2) else 0,
            "dur": dur_str,
            "dur_min": dur_minutes,
            "transfers": transfers,
            "layovers": layovers,
        },
        j,
    )


# OFFER_DATE_FROM_PAGE: дата выдачи — строка над «N пассажир…»: «10 декабря» или «С 16 декабря до 20 декабря».
# Строки «17 дек» в карточках — дата прилёта на следующий день (только у плеч через полночь), их не берём.
_TEXT_DATE_OW_RE = re.compile(r"^(\d{1,2}) ([а-яё]+)$", re.IGNORECASE)
_TEXT_DATE_RT_RE = re.compile(r"^с (\d{1,2}) ([а-яё]+) до (\d{1,2}) ([а-яё]+)$", re.IGNORECASE)
_PASSENGERS_RE = re.compile(r"^\d+ пассажир", re.IGNORECASE)


def _text_dates(lines: list[str], query: Query | None) -> tuple[Any, Any]:
    """Даты выдачи из текста страницы; флаг выключен, строки нет или она не разобралась — даты запроса, как раньше."""
    depart = query.depart if query is not None else None
    back = query.return_date if query is not None else None
    if query is None or not offer_date_from_page_enabled():
        return depart, back
    for head, nxt in zip(lines, lines[1:]):
        if not _PASSENGERS_RE.match(nxt):
            continue
        m_rt = _TEXT_DATE_RT_RE.match(head)
        if m_rt:
            there = ru_day_month(m_rt.group(1), m_rt.group(2), query.depart)
            ret = ru_day_month(m_rt.group(3), m_rt.group(4), query.return_date or query.depart)
            return there or depart, ret or back
        m_ow = _TEXT_DATE_OW_RE.match(head)
        if m_ow:
            return ru_day_month(m_ow.group(1), m_ow.group(2), query.depart) or depart, back
        break
    return depart, back


def _leg_iso(base: Any, info: dict[str, Any]) -> tuple[str | None, str | None]:
    if base is None:
        return None, None
    days = info["plus_days"] or info["dur_min"] // (24 * 60)
    if not info["plus_days"] and info["arr_time"] < info["dep_time"]:
        days += 1
    dep_at = f"{base.isoformat()}T{info['dep_time']}"
    arr_at = f"{(base + timedelta(days=days)).isoformat()}T{info['arr_time']}"
    return dep_at, arr_at


def _parse_yandex_travel_text_rt(text: str, query: Query) -> list[Offer]:
    """Карточки «туда-обратно» из текста страницы: нога туда, нога обратно, общая цена."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    n = len(lines)
    offers: list[Offer] = []
    seen: set[tuple[Any, ...]] = set()
    currency = str(query.currency or "RUB").upper()
    depart_base, back_base = _text_dates(lines, query)

    i = 0
    while i < n:
        first = _read_text_leg(lines, i)
        if first is None:
            i += 1
            continue
        leg1, j = first
        if j >= n or not _TIME_RE.match(lines[j]):
            i += 1
            continue
        second = _read_text_leg(lines, j)
        if second is None:
            i += 1
            continue
        leg2, p = second
        if p >= n or not _is_price_line(lines[p]):
            i += 1
            continue
        digits = "".join(re.findall(r"\d+", lines[p]))
        price = int(digits) if digits else 0
        if price <= 0:
            i += 1
            continue

        cur = i - 1
        carry_on = None
        while cur >= 0 and _DATE_LINE_RE.match(lines[cur]):
            cur -= 1
        if cur >= 0 and _is_cabin_luggage_line(lines[cur]):
            carry_on = "ручная кладь есть"
            cur -= 1
            while cur >= 0 and _DATE_LINE_RE.match(lines[cur]):
                cur -= 1
        airline = None
        while cur >= max(0, i - 6):
            val = lines[cur]
            val_l = val.lower()
            if val_l in _BADGE_WORDS or re.search(r"^\d+\s*вариант", val_l):
                cur -= 1
                continue
            if "₽" in val or re.match(r"^от\s*\d+", val_l) or _TIME_RE.match(val) or _is_cabin_luggage_line(val):
                break
            airline = val
            break
        if not airline:
            i += 1
            continue

        key = (airline, leg1["dep_time"], leg1["arr_time"], leg2["dep_time"], leg2["arr_time"], price)
        if key in seen:
            i = p + 1
            continue
        seen.add(key)

        dep_at, arr_at = _leg_iso(depart_base, leg1)
        bdep_at, barr_at = _leg_iso(back_base, leg2)
        offer = Offer(
            site="yandex_travel",
            price=price,
            currency=currency,
            airline=airline,
            depart_time=leg1["dep_time"],
            arrive_time=leg1["arr_time"],
            duration=leg1["dur"],
            transfers=leg1["transfers"],
            baggage=None,  # Текстовая карточка не подтверждает условия сдаваемого багажа.
            carry_on=carry_on,
            layovers=leg1["layovers"],
            depart_at=dep_at,
            arrive_at=arr_at,
            back=Leg(
                airline=airline,
                depart_time=leg2["dep_time"],
                arrive_time=leg2["arr_time"],
                duration=leg2["dur"],
                transfers=leg2["transfers"],
                layovers=leg2["layovers"],
                depart_at=bdep_at,
                arrive_at=barr_at,
            ),
        )
        offer.offer_id = compute_offer_id(offer)
        offers.append(offer)
        i = p + 1

    offers.sort(key=lambda o: o.price)
    return offers


def _parse_yandex_travel_text(text: str | None, query: Query | None) -> list[Offer]:
    """Разбирает карточки рейсов из текстового представления страницы Яндекс Путешествий."""
    if not text:
        return []

    # Билеты «туда-обратно»: две ноги подряд и одна общая цена
    if query is not None and query.return_date is not None:
        return _parse_yandex_travel_text_rt(text, query)

    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    n = len(lines)
    if n == 0:
        return []

    offers: list[Offer] = []
    seen_cards: set[tuple[str | None, str, str, str, str, int]] = set()

    base_date, _ = _text_dates(lines, query)
    currency = str(query.currency or "RUB").upper() if query is not None else "RUB"

    i = 0
    while i < n:
        if not _TIME_RE.match(lines[i]):
            i += 1
            continue

        k = i
        # Опорная связка: время вылета (k), длительность (k+1), время прилёта (k+2),
        # аэропорт вылета (k+3), пересадки (k+4), аэропорт прилёта (k+5), цена (k+6)
        if k + 6 >= n:
            i += 1
            continue

        dur_line = lines[k + 1]
        arr_line = lines[k + 2]
        dep_apt = lines[k + 3]
        transfers_line = lines[k + 4]
        arr_apt = lines[k + 5]
        price_line = lines[k + 6]

        dur_str, dur_minutes = _parse_text_duration(dur_line)
        if not dur_str:
            i += 1
            continue

        m_arr = re.match(r"^(\d{1,2}:\d{2})(?:\s*\+(\d+))?$", arr_line)
        if not m_arr:
            i += 1
            continue
        arr_time = m_arr.group(1)
        plus_days = int(m_arr.group(2)) if m_arr.group(2) else 0

        if not _AIRPORT_RE.match(dep_apt):
            i += 1
            continue

        transfers_count, layovers = _parse_transfers_text(transfers_line)
        if transfers_count is None:
            i += 1
            continue

        if not _AIRPORT_RE.match(arr_apt):
            i += 1
            continue

        clean_price = re.sub(r"\s+", "", price_line)
        if not _PRICE_RE.fullmatch(clean_price):
            i += 1
            continue

        digits = "".join(re.findall(r"\d+", clean_price))
        if not digits:
            i += 1
            continue
        price = int(digits)
        if price <= 0:
            i += 1
            continue

        # Поиск авиакомпании и ручной клади перед временем вылета
        carry_on = None
        cur = k - 1
        if cur >= 0 and _is_cabin_luggage_line(lines[cur]):
            carry_on = "ручная кладь есть"
            cur -= 1

        airline = None
        while cur >= max(0, k - 5):
            val = lines[cur]
            val_l = val.lower()
            if val_l in _BADGE_WORDS or re.search(r"^\d+\s*вариант", val_l):
                cur -= 1
                continue
            # Граница предыдущей карточки или блока
            if (
                "₽" in val
                or re.match(r"^от\s*\d+", val_l)
                or _PRICE_RE.match(re.sub(r"\s+", "", val))
                or _TIME_RE.match(val)
                or _is_cabin_luggage_line(val)
            ):
                break
            airline = val
            break

        if not airline:
            i += 1
            continue

        # Дедупликация карточек (авиакомпания, время вылета, время прилёта, аэропорты, цена)
        dep_time = lines[k]
        card_key = (airline, dep_time, arr_time, dep_apt, arr_apt, price)
        if card_key in seen_cards:
            i = k + 7
            continue
        seen_cards.add(card_key)

        dep_at = arr_at = None
        if base_date is not None:
            dep_at = f"{base_date.isoformat()}T{dep_time}"
            if plus_days:
                days_offset = plus_days
            else:
                days_offset = dur_minutes // (24 * 60)
                if arr_time < dep_time:
                    days_offset += 1
            arr_at = f"{(base_date + timedelta(days=days_offset)).isoformat()}T{arr_time}"

        offer = Offer(
            site="yandex_travel",
            price=price,
            currency=currency,
            airline=airline,
            depart_time=dep_time,
            arrive_time=arr_time,
            duration=dur_str,
            transfers=transfers_count,
            baggage=None,  # Текстовая карточка не подтверждает условия сдаваемого багажа.
            carry_on=carry_on,
            url=None,
            flight_numbers=None,
            aircraft=None,
            layovers=layovers,
            depart_at=dep_at,
            arrive_at=arr_at,
            back=None,
        )
        offer.offer_id = compute_offer_id(offer)
        offers.append(offer)

        i = k + 7

    offers.sort(key=lambda o: o.price)
    return offers


@register_parser("yandex_travel")
def parse_yandex_travel(snapshot: Snapshot, query: Query) -> list[Offer]:
    """Разбирает JSON-ответы Яндекс Путешествий (/api/avia/search/results) из snapshot в список Offer."""
    if not snapshot or getattr(snapshot, "blocked", False):
        return []

    flights_ref: dict[str, Any] = {}
    companies_ref: dict[Any, dict[str, Any]] = {}
    avia_companies_ref: dict[Any, dict[str, Any]] = {}
    company_tariffs_ref: dict[str, dict[str, Any]] = {}
    stations_ref: dict[Any, dict[str, Any]] = {}
    settlements_ref: dict[Any, dict[str, Any]] = {}

    fares: list[Any] = []
    seen_bodies: set[str] = set()

    for url, body in (snapshot.json_payloads or []):
        if "/api/avia/search/results" not in url or not isinstance(body, str) or body in seen_bodies:
            continue
        seen_bodies.add(body)
        try:
            raw_data = json.loads(body)
        except Exception:
            continue
        data = _unwrap_payload(raw_data)
        if not isinstance(data, dict):
            continue

        try:
            # Объединяем справочники всех порций
            ref = data.get("reference")
            if isinstance(ref, dict):
                flights = ref.get("flights")
                if isinstance(flights, list):
                    for fl in flights:
                        if isinstance(fl, dict) and "key" in fl:
                            flights_ref[str(fl["key"])] = fl
                elif isinstance(flights, dict):
                    for k, fl in flights.items():
                        if isinstance(fl, dict):
                            flights_ref[str(fl.get("key", k))] = fl

                companies = ref.get("companies")
                if isinstance(companies, list):
                    for c in companies:
                        if isinstance(c, dict) and "id" in c:
                            companies_ref[c["id"]] = c
                elif isinstance(companies, dict):
                    for k, c in companies.items():
                        if isinstance(c, dict):
                            companies_ref[c.get("id", k)] = c

                avia_companies = ref.get("aviaCompanies")
                if isinstance(avia_companies, list):
                    for ac in avia_companies:
                        if isinstance(ac, dict) and "id" in ac:
                            avia_companies_ref[ac["id"]] = ac
                elif isinstance(avia_companies, dict):
                    for k, ac in avia_companies.items():
                        if isinstance(ac, dict):
                            avia_companies_ref[ac.get("id", k)] = ac

                company_tariffs = ref.get("companyTariffs")
                if isinstance(company_tariffs, (list, dict)):
                    items = (company_tariffs.items() if isinstance(company_tariffs, dict)
                             else ((None, ct) for ct in company_tariffs))
                    for k, ct in items:
                        tariff_id = ct.get("id", k) if isinstance(ct, dict) else None
                        if type(tariff_id) in (str, int):
                            company_tariffs_ref[str(tariff_id)] = ct

                stations = ref.get("stations")
                if isinstance(stations, list):
                    for s in stations:
                        if isinstance(s, dict) and "id" in s:
                            stations_ref[s["id"]] = s
                elif isinstance(stations, dict):
                    for k, s in stations.items():
                        if isinstance(s, dict):
                            stations_ref[s.get("id", k)] = s

                settlements = ref.get("settlements")
                if isinstance(settlements, list):
                    for se in settlements:
                        if isinstance(se, dict) and "id" in se:
                            settlements_ref[se["id"]] = se
                elif isinstance(settlements, dict):
                    for k, se in settlements.items():
                        if isinstance(se, dict):
                            settlements_ref[se.get("id", k)] = se

            variants = data.get("variants")
            if isinstance(variants, dict) and isinstance(variants.get("fares"), list):
                fares.extend(variants["fares"])
        except Exception:
            continue

    is_roundtrip = query.return_date is not None
    total = skipped = 0
    # Маршрут разбираем один раз, даже если его вернули несколько раз с разными ценами.
    best: dict[_Route, dict[str | None, tuple[int, dict[str, Any]]]] = {}
    counts: dict[_Route, int] = {}
    for fare in fares:
        total += 1
        if not isinstance(fare, dict):
            skipped += 1
            continue
        route = fare.get("route")
        prices = fare.get("prices")
        if not isinstance(route, list) or not isinstance(prices, list):
            skipped += 1
            continue
        if not route or not route[0] or (is_roundtrip and (len(route) < 2 or not route[1])):
            skipped += 1
            continue
        if any(not isinstance(leg, list) or None in leg for leg in route):
            skipped += 1
            continue
        route_key = tuple(tuple(str(k) for k in leg) for leg in route)
        requested_legs = route_key[:2] if is_roundtrip else route_key[:1]
        accepted = False
        for p in prices:
            if not isinstance(p, dict) or not isinstance(p.get("tariff"), dict):
                continue
            value = p["tariff"].get("value")
            if isinstance(value, bool):
                continue
            try:
                price = int(round(float(value)))
            except (ValueError, TypeError, OverflowError):
                continue
            if price <= 0:
                continue
            baggage = _baggage_label(p, requested_legs, flights_ref, company_tariffs_ref)
            choices = best.setdefault(route_key, {})
            if baggage not in choices or price < choices[baggage][0]:
                choices[baggage] = (price, p)
            accepted = True
        if accepted:
            counts[route_key] = counts.get(route_key, 0) + 1
        else:
            skipped += 1

    offers: list[Offer] = []
    references = (flights_ref, companies_ref, avia_companies_ref, stations_ref, settlements_ref)
    for route_key, choices in best.items():
        try:
            out_info = _parse_leg(route_key[0], *references)
            back_info = _parse_leg(route_key[1], *references) if is_roundtrip else None
            if not out_info or (is_roundtrip and not back_info):
                skipped += counts[route_key]
                continue
            for baggage, (price, proposal) in choices.items():
                curr = str(proposal["tariff"].get("currency") or query.currency or "RUB").upper()
                offers.append(
                    Offer(
                        site="yandex_travel",
                        price=price,
                        currency="RUB" if curr == "RUR" else curr,
                        baggage=baggage,
                        carry_on=_get_carry_on(proposal),
                        back=Leg(**back_info) if back_info else None,
                        **out_info,
                    )
                )
        except Exception:
            # Статистика пропусков считает исходные элементы fares, а не варианты багажа.
            skipped += counts[route_key]

    if offers:
        offers.sort(key=lambda o: o.price)
        return ParsedOffers(offers, total=total, skipped=skipped)

    # Запасной разбор по тексту страницы (snapshot.text),
    # срабатывает ТОЛЬКО когда по JSON не получилось ни одного оффера
    text = getattr(snapshot, "text", "") or ""
    if text:
        text_offers = _parse_yandex_travel_text(text, query)
        logger.info("yandex: разобрано %d карточек из текста страницы (нет JSON)", len(text_offers))
        return ParsedOffers(text_offers, total=total + len(text_offers), skipped=skipped)

    return ParsedOffers(total=total, skipped=skipped)


# Привязываем results_complete к функции парсера для pipeline.py
parse_yandex_travel.results_complete = results_complete  # type: ignore[attr-defined]
parse_yandex_travel.results_pending = results_pending  # type: ignore[attr-defined]
