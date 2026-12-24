"""Парсер живой выдачи Aviakassa (aviakassa.com) по JSON-ответам /api/v4/avia/search/get-recommendations."""
from __future__ import annotations

from datetime import datetime
import json
import logging
from typing import Any

from ..collector import Snapshot
from ..models import Leg, Offer, Query
from ..offers import compute_offer_id
from . import ParsedOffers, register_parser
from .travelpayouts import format_duration

log = logging.getLogger("avia.parsers.aviakassa")

AVIAKASSA_SEARCH_BASE = "https://www.aviakassa.com/avia/search"


def _parse_ru_dt(point: Any) -> tuple[str | None, str | None]:
    """Извлекает (HH:MM, YYYY-MM-DDTHH:MM) из блока dep/arr Aviakassa (date='DD.MM.YYYY', time='HH:MM')."""
    if not isinstance(point, dict):
        return None, None
    raw_date = point.get("date")
    raw_time = point.get("time")
    raw_dt = point.get("datetime")
    if (not raw_date or not raw_time) and isinstance(raw_dt, str) and " " in raw_dt:
        d_part, t_part = raw_dt.strip().split(" ", 1)
        raw_date = raw_date or d_part
        raw_time = raw_time or t_part[:5]
    if not isinstance(raw_date, str) or not isinstance(raw_time, str):
        return None, None
    raw_date = raw_date.strip()
    raw_time = raw_time.strip()[:5]
    if len(raw_time) != 5 or raw_time[2] != ":":
        return None, None
    try:
        dt = datetime.strptime(f"{raw_date} {raw_time}", "%d.%m.%Y %H:%M")
    except ValueError:
        return None, None
    return raw_time, dt.strftime("%Y-%m-%dT%H:%M")


def _point_codes(point: Any) -> set[str]:
    codes: set[str] = set()
    if not isinstance(point, dict):
        return codes
    for key in ("airport", "city"):
        obj = point.get(key)
        if isinstance(obj, dict):
            code = obj.get("code")
            if isinstance(code, str) and code.strip():
                codes.add(code.strip().upper())
    return codes


def _format_layover_time(diff_sec: float | int) -> str:
    if diff_sec <= 0:
        return "0 мин"
    diff_min = int(round(diff_sec / 60))
    h, m = divmod(diff_min, 60)
    if h > 0 and m > 0:
        return f"{h} ч {m} мин"
    if h > 0:
        return f"{h} ч"
    return f"{m} мин"


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _carrier_info(seg: dict[str, Any]) -> tuple[str | None, str | None]:
    """Возвращает (название авиакомпании, IATA-код) для сегмента."""
    for key in ("marketing_supplier", "carrier", "operating_supplier", "validating_supplier"):
        obj = seg.get(key)
        if isinstance(obj, dict):
            code = obj.get("code")
            title = obj.get("title")
            code_s = code.strip().upper() if isinstance(code, str) and code.strip() else None
            title_s = title.strip() if isinstance(title, str) and title.strip() else None
            if title_s or code_s:
                return title_s or code_s, code_s
    return None, None


def _build_leg(
    segs: list[dict[str, Any]],
    expected_origin: str,
    expected_dest: str,
    expected_day: str,
    fallback_total_min: int | None = None,
) -> dict[str, Any] | None:
    if not segs or not all(isinstance(s, dict) for s in segs):
        return None

    first, last = segs[0], segs[-1]
    dep_codes = _point_codes(first.get("dep"))
    arr_codes = _point_codes(last.get("arr"))
    if dep_codes and expected_origin.upper() not in dep_codes:
        return None
    if arr_codes and expected_dest.upper() not in arr_codes:
        return None

    dep_time, dep_at = _parse_ru_dt(first.get("dep"))
    arr_time, arr_at = _parse_ru_dt(last.get("arr"))
    if not dep_at or dep_at[:10] != expected_day:
        return None

    # Длительность плеча в минутах
    dur_min: int | None = None
    if len(segs) == 1:
        dur_min = _int_or_none(first.get("route_duration"))
        if dur_min is None:
            dur_obj = first.get("duration")
            if isinstance(dur_obj, dict):
                flight_obj = dur_obj.get("flight")
                if isinstance(flight_obj, dict):
                    dur_min = _int_or_none(flight_obj.get("common"))
    else:
        dep_ts = _int_or_none((first.get("dep") or {}).get("ts"))
        arr_ts = _int_or_none((last.get("arr") or {}).get("ts"))
        if dep_ts is not None and arr_ts is not None and arr_ts > dep_ts:
            dur_min = (arr_ts - dep_ts) // 60
        if dur_min is None:
            dur_min = _int_or_none(first.get("route_duration")) or fallback_total_min
    duration = format_duration(dur_min) if dur_min and dur_min > 0 else None

    airlines: list[str] = []
    flight_numbers: list[str] = []
    aircraft: str | None = None
    for seg in segs:
        title, code = _carrier_info(seg)
        if title and title not in airlines:
            airlines.append(title)
        fnum = seg.get("flight_number")
        fnum_s = str(fnum).strip() if fnum not in (None, "") else ""
        if fnum_s:
            fn = f"{code}{fnum_s}" if (code and not fnum_s.upper().startswith(code)) else fnum_s.upper()
            flight_numbers.append(fn)
        if aircraft is None and isinstance(seg.get("aircraft"), dict):
            ac = seg["aircraft"].get("title") or seg["aircraft"].get("code")
            if isinstance(ac, str) and ac.strip():
                aircraft = ac.strip()

    layovers: list[str] = []
    layover_times: list[list[str]] = []
    for i in range(len(segs) - 1):
        prev_arr = segs[i].get("arr") or {}
        next_dep = segs[i + 1].get("dep") or {}
        city_title = (prev_arr.get("city") or {}).get("title") if isinstance(prev_arr.get("city"), dict) else None
        ap_code = (prev_arr.get("airport") or {}).get("code") if isinstance(prev_arr.get("airport"), dict) else None
        place = (city_title.strip() if isinstance(city_title, str) and city_title.strip() else None) or (
            ap_code.strip().upper() if isinstance(ap_code, str) and ap_code.strip() else ""
        )
        t1 = _int_or_none(prev_arr.get("ts"))
        t2 = _int_or_none(next_dep.get("ts"))
        dur_str = _format_layover_time(t2 - t1) if (t1 is not None and t2 is not None and t2 > t1) else ""
        if place and dur_str:
            layovers.append(f"{place}, {dur_str}")
        elif place:
            layovers.append(place)
        elif dur_str:
            layovers.append(dur_str)

        _, prev_arr_iso = _parse_ru_dt(prev_arr)
        _, next_dep_iso = _parse_ru_dt(next_dep)
        if prev_arr_iso and next_dep_iso:
            layover_times.append([prev_arr_iso, next_dep_iso])

    return {
        "airline": ", ".join(airlines) if airlines else None,
        "depart_time": dep_time,
        "arrive_time": arr_time,
        "depart_at": dep_at,
        "arrive_at": arr_at,
        "duration": duration,
        "transfers": max(0, len(segs) - 1),
        "flight_numbers": flight_numbers or None,
        "aircraft": aircraft,
        "layovers": layovers or None,
        "layover_times": layover_times if layovers and len(layover_times) == len(layovers) else None,
    }


def _extract_baggage(all_segs: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Определяет багаж ('с багажом ...' / 'без багажа') и ручную кладь по полям baggage/cbaggage сегментов."""
    bag_pieces: list[int] = []
    bag_weights: list[int] = []
    cbag_pieces: list[int] = []
    cbag_weights: list[int] = []

    for seg in all_segs:
        bag = seg.get("baggage")
        if isinstance(bag, dict):
            p = _int_or_none(bag.get("piece"))
            w = _int_or_none(bag.get("weight"))
            if p is not None:
                bag_pieces.append(p)
            elif w is not None and w > 0:
                bag_pieces.append(1)
            if w is not None and w > 0:
                bag_weights.append(w)

        cbag = seg.get("cbaggage")
        if isinstance(cbag, dict):
            cp = _int_or_none(cbag.get("piece"))
            cw = _int_or_none(cbag.get("weight"))
            if cp is not None:
                cbag_pieces.append(cp)
            elif cw is not None and cw > 0:
                cbag_pieces.append(1)
            if cw is not None and cw > 0:
                cbag_weights.append(cw)

    baggage: str | None = None
    if len(bag_pieces) == len(all_segs) and bag_pieces:
        if all(p >= 1 for p in bag_pieces):
            if len(bag_weights) == len(all_segs):
                baggage = f"с багажом ({min(bag_weights)} кг)"
            else:
                baggage = "с багажом"
        elif any(p == 0 for p in bag_pieces):
            baggage = "без багажа"
    elif any(p == 0 for p in bag_pieces):
        baggage = "без багажа"

    carry_on: str | None = None
    if len(cbag_pieces) == len(all_segs) and cbag_pieces and all(p >= 1 for p in cbag_pieces):
        if len(cbag_weights) == len(all_segs):
            carry_on = f"{min(cbag_weights)} кг"
        else:
            carry_on = f"{min(cbag_pieces)} шт"

    return baggage, carry_on


def _extract_price(rec: dict[str, Any], currency: str) -> int | None:
    price_map = rec.get("price")
    if not isinstance(price_map, dict):
        return None
    cur_obj = price_map.get(currency.upper())
    if not isinstance(cur_obj, dict):
        return None
    amount = _int_or_none(cur_obj.get("amount"))
    if amount is None or amount <= 0:
        return None
    return amount


def _split_directions(segs: list[dict[str, Any]], is_rt: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    out_segs: list[dict[str, Any]] = []
    ret_segs: list[dict[str, Any]] = []
    for seg in segs:
        if not isinstance(seg, dict):
            return [], []
        direction = seg.get("direction")
        if direction in (0, "0", None):
            out_segs.append(seg)
        elif direction in (1, "1"):
            ret_segs.append(seg)
        else:
            return [], []
    if is_rt:
        return out_segs, ret_segs
    if ret_segs:
        return [], []
    return out_segs, []


def _parse_payload(payload: dict[str, Any], q: Query, page_url: str | None) -> tuple[list[Offer], int, int]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], 0, 0
    recs = data.get("recommendations")
    if not isinstance(recs, list):
        return [], 0, 0

    is_rt = q.return_date is not None
    depart_iso = q.depart.isoformat()
    return_iso = q.return_date.isoformat() if q.return_date else None
    currency = q.currency.upper()

    offers: list[Offer] = []
    total = 0
    skipped = 0

    for rec in recs:
        total += 1
        if not isinstance(rec, dict):
            skipped += 1
            continue

        price = _extract_price(rec, currency)
        if price is None:
            skipped += 1
            continue

        raw_segs = rec.get("segments")
        if not isinstance(raw_segs, list) or not raw_segs:
            skipped += 1
            continue

        out_segs, ret_segs = _split_directions(raw_segs, is_rt)
        if not out_segs or (is_rt and not ret_segs):
            skipped += 1
            continue

        rec_dur = _int_or_none(rec.get("duration")) if not is_rt else None
        out_leg = _build_leg(out_segs, q.origin, q.destination, depart_iso, fallback_total_min=rec_dur)
        if out_leg is None:
            skipped += 1
            continue

        back_obj: Leg | None = None
        if is_rt and return_iso is not None:
            ret_leg = _build_leg(ret_segs, q.destination, q.origin, return_iso)
            if ret_leg is None:
                skipped += 1
                continue
            back_obj = Leg(**ret_leg)

        baggage, carry_on = _extract_baggage(out_segs + ret_segs)
        offer = Offer(
            site="aviakassa",
            price=price,
            currency=currency,
            airline=out_leg["airline"],
            depart_time=out_leg["depart_time"],
            arrive_time=out_leg["arrive_time"],
            depart_at=out_leg["depart_at"],
            arrive_at=out_leg["arrive_at"],
            duration=out_leg["duration"],
            transfers=out_leg["transfers"],
            baggage=baggage,
            carry_on=carry_on,
            flight_numbers=out_leg["flight_numbers"],
            aircraft=out_leg["aircraft"],
            layovers=out_leg["layovers"],
            layover_times=out_leg["layover_times"],
            back=back_obj,
            url=page_url,
        )
        offer.offer_id = compute_offer_id(offer)
        offers.append(offer)

    return offers, total, skipped


@register_parser("aviakassa")
def parse_aviakassa(snap: Snapshot, q: Query) -> list[Offer]:
    """Разбирает снимок выдачи Aviakassa по XHR-ответам get-recommendations."""
    page_url = snap.url if (snap.url and snap.url.startswith(AVIAKASSA_SEARCH_BASE)) else snap.url
    all_offers: list[Offer] = []
    total = 0
    skipped = 0

    for url, body in snap.json_payloads or []:
        if "get-recommendations" not in url:
            continue
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        chunk, chunk_total, chunk_skipped = _parse_payload(payload, q, page_url)
        all_offers.extend(chunk)
        total += chunk_total
        skipped += chunk_skipped

    # Дедупликация одинаковых билетов (если пришло несколько снимков get-recommendations),
    # оставляем минимальную цену на (offer_id, baggage).
    best_by_key: dict[tuple[str, str | None], Offer] = {}
    for o in all_offers:
        key = (o.offer_id, o.baggage)
        prev = best_by_key.get(key)
        if prev is None or o.price < prev.price:
            best_by_key[key] = o

    deduped = sorted(best_by_key.values(), key=lambda o: o.price)
    return ParsedOffers(deduped, total=total, skipped=skipped)


def results_complete(snapshot: Snapshot | None) -> bool:
    """Выдача Aviakassa завершена, если пришёл успешный JSON get-recommendations."""
    if not snapshot or not snapshot.json_payloads:
        return False
    for url, body in snapshot.json_payloads:
        if "get-recommendations" not in url:
            continue
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("success") is True:
            data = payload.get("data")
            if isinstance(data, dict) and isinstance(data.get("recommendations"), list):
                return True
    return False


parse_aviakassa.results_complete = results_complete  # type: ignore[attr-defined]

