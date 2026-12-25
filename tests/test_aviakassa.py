"""Тесты парсера Aviakassa (aviakassa.com) по реальной схеме JSON get-recommendations."""
from __future__ import annotations

from datetime import date
import json

from avia import chrome_worker
from avia.collector import Snapshot, _has_aviakassa_recommendations, should_save_response
from avia.config import load_sites
from avia.formatting import offer_line, site_label
from avia.models import Query
from avia.offers import baggage_state
from avia.parsers import PARSERS
from avia.parsers.aviakassa import parse_aviakassa
from avia.sites import build_url


def _seg(
    *,
    dep_ap: str,
    dep_city: str,
    dep_date: str,
    dep_time: str,
    dep_ts: int,
    arr_ap: str,
    arr_city: str,
    arr_city_title: str,
    arr_date: str,
    arr_time: str,
    arr_ts: int,
    carrier_code: str,
    carrier_title: str,
    flight_number: str,
    duration_min: int,
    direction: int = 0,
    bag_piece: int = 0,
    bag_weight: int | None = None,
    cbag_piece: int = 1,
    cbag_weight: int | None = 10,
    aircraft_title: str = "Boeing 737-800",
) -> dict:
    return {
        "direction": direction,
        "flight_number": flight_number,
        "route_duration": duration_min,
        "duration": {"flight": {"common": duration_min, "hour": duration_min // 60, "minute": duration_min % 60}},
        "dep": {
            "date": dep_date,
            "time": dep_time,
            "datetime": f"{dep_date} {dep_time}:00",
            "ts": dep_ts,
            "airport": {"code": dep_ap},
            "city": {"code": dep_city, "title": dep_city},
        },
        "arr": {
            "date": arr_date,
            "time": arr_time,
            "datetime": f"{arr_date} {arr_time}:00",
            "ts": arr_ts,
            "airport": {"code": arr_ap},
            "city": {"code": arr_city, "title": arr_city_title},
        },
        "marketing_supplier": {"code": carrier_code, "title": carrier_title},
        "operating_supplier": {"code": carrier_code, "title": carrier_title},
        "carrier": {"code": carrier_code, "title": carrier_title},
        "aircraft": {"code": "73H", "title": aircraft_title},
        "is_baggage": True,  # Aviakassa ставит True даже на безбагажных тарифах!
        "baggage": {"piece": bag_piece, "weight": bag_weight},
        "cbaggage": {"piece": cbag_piece, "weight": cbag_weight},
    }


def _snap(recs: list[dict], url: str = "https://www.aviakassa.com/avia/search?adt=1") -> Snapshot:
    payload = {"success": True, "code": 0, "data": {"trips_count": len(recs), "recommendations": recs}}
    return Snapshot(
        url=url,
        text="",
        json_payloads=[("https://www.aviakassa.com/api/v4/avia/search/get-recommendations", json.dumps(payload))],
        desktop=True,
    )


def test_site_config_urls_and_chrome_worker_support():
    site = next(s for s in load_sites() if s.name == "aviakassa")
    assert site.enabled and site.parser == "aviakassa"
    assert "aviakassa" in PARSERS
    assert site_label("aviakassa") == "Авиакасса"

    q_ow = Query("MOW", "LED", date(2027, 1, 25), adults=1)
    url_ow = build_url(site, q_ow)
    assert "segments[0][0][from]=MOW" in url_ow
    assert "segments[0][0][to]=LED" in url_ow
    assert "segments[0][0][date]=25.01.2027" in url_ow
    assert "adt=1" in url_ow
    assert chrome_worker.supported(site, q_ow)

    q_rt = Query("MOW", "LED", date(2027, 1, 25), adults=2, return_date=date(2027, 2, 1))
    url_rt = build_url(site, q_rt)
    assert "segments[0][1][from]=LED" in url_rt
    assert "segments[0][1][to]=MOW" in url_rt
    assert "segments[0][1][date]=01.02.2027" in url_rt
    assert "adt=2" in url_rt
    assert chrome_worker.supported(site, q_rt)


def test_collector_helpers_for_aviakassa():
    url = "https://www.aviakassa.com/api/v4/avia/search/get-recommendations?adt=1"
    assert should_save_response(url, 1_500_000)
    assert _has_aviakassa_recommendations(json.dumps({"success": True, "data": {"trips_count": 2, "recommendations": [{}]}}))
    assert _has_aviakassa_recommendations(json.dumps({"success": True, "data": {"trips_count": 0, "recommendations": []}}))
    assert not _has_aviakassa_recommendations(json.dumps({"success": False, "data": {"recommendations": []}}))
    assert not _has_aviakassa_recommendations("not json")


def test_parse_one_way_baggage_and_transfer():
    rec_nobag = {
        "duration": 95,
        "is_baggage": True,
        "price": {"RUB": {"fare": 4394, "amount": 4781}},
        "segments": [
            _seg(
                dep_ap="VKO", dep_city="MOW", dep_date="25.01.2027", dep_time="07:00", dep_ts=1800849600,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="08:35", arr_ts=1800855300,
                carrier_code="DP", carrier_title="Pobeda", flight_number="201",
                duration_min=95, bag_piece=0, bag_weight=None, cbag_piece=1, cbag_weight=None,
            )
        ],
    }
    rec_withbag = {
        "duration": 105,
        "is_baggage": True,
        "price": {"RUB": {"fare": 5000, "amount": 5640}},
        "segments": [
            _seg(
                dep_ap="DME", dep_city="MOW", dep_date="25.01.2027", dep_time="10:00", dep_ts=1800860400,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="11:45", arr_ts=1800866700,
                carrier_code="S7", carrier_title="S7 Airlines", flight_number="1007",
                duration_min=105, bag_piece=1, bag_weight=23, cbag_piece=1, cbag_weight=10,
                aircraft_title="Airbus A320",
            )
        ],
    }
    rec_transfer = {
        "duration": 975,
        "is_baggage": True,
        "price": {"RUB": {"amount": 7150}},
        "segments": [
            _seg(
                dep_ap="SVO", dep_city="MOW", dep_date="25.01.2027", dep_time="07:30", dep_ts=1800851400,
                arr_ap="KZN", arr_city="KZN", arr_city_title="Казань",
                arr_date="25.01.2027", arr_time="09:10", arr_ts=1800857400,
                carrier_code="DP", carrier_title="Pobeda", flight_number="6841",
                duration_min=100, bag_piece=0,
            ),
            _seg(
                dep_ap="KZN", dep_city="KZN", dep_date="25.01.2027", dep_time="21:10", dep_ts=1800900600,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="23:45", arr_ts=1800909900,
                carrier_code="N4", carrier_title="Nordwind", flight_number="248",
                duration_min=155, bag_piece=0,
            ),
        ],
    }

    q = Query("MOW", "LED", date(2027, 1, 25))
    offers = parse_aviakassa(_snap([rec_transfer, rec_withbag, rec_nobag]), q)
    assert len(offers) == 3
    assert [o.price for o in offers] == [4781, 5640, 7150]

    # Безбагажный тариф корректно помечен как «без багажа», несмотря на is_baggage=True
    assert offers[0].airline == "Pobeda"
    assert offers[0].depart_at == "2027-01-25T07:00"
    assert offers[0].arrive_at == "2027-01-25T08:35"
    assert offers[0].duration == "1ч 35м"
    assert offers[0].transfers == 0
    assert offers[0].flight_numbers == ["DP201"]
    assert offers[0].baggage == "без багажа"
    assert baggage_state(offers[0]) is False
    assert offers[0].carry_on == "1 шт"

    # С багажом 23 кг
    assert offers[1].baggage == "с багажом (23 кг)"
    assert baggage_state(offers[1]) is True
    assert offers[1].carry_on == "10 кг"
    assert offers[1].aircraft == "Airbus A320"

    # С пересадкой в Казани (12 ч)
    assert offers[2].transfers == 1
    assert offers[2].airline == "Pobeda, Nordwind"
    assert offers[2].flight_numbers == ["DP6841", "N4248"]
    assert offers[2].duration == "16ч 15м"
    assert offers[2].layovers == ["Казань, 12 ч"]
    assert offers[2].layover_times == [["2027-01-25T09:10", "2027-01-25T21:10"]]


def test_parse_round_trip_and_formatting():
    rec_rt = {
        "duration": 200,
        "price": {"RUB": {"amount": 12944}},
        "segments": [
            _seg(
                dep_ap="DME", dep_city="MOW", dep_date="25.01.2027", dep_time="16:10", dep_ts=1800882600,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="17:55", arr_ts=1800888900,
                carrier_code="S7", carrier_title="S7 Airlines", flight_number="1015",
                duration_min=105, direction=0, bag_piece=1, bag_weight=23,
            ),
            _seg(
                dep_ap="LED", dep_city="LED", dep_date="01.02.2027", dep_time="18:45", dep_ts=1801496700,
                arr_ap="VKO", arr_city="MOW", arr_city_title="Москва",
                arr_date="01.02.2027", arr_time="20:20", arr_ts=1801502400,
                carrier_code="DP", carrier_title="Pobeda", flight_number="6824",
                duration_min=95, direction=1, bag_piece=0,
            ),
        ],
    }

    q = Query("MOW", "LED", date(2027, 1, 25), adults=2, return_date=date(2027, 2, 1))
    offers = parse_aviakassa(_snap([rec_rt]), q)
    assert len(offers) == 1
    o = offers[0]
    assert o.price == 12944
    assert o.depart_at == "2027-01-25T16:10"
    assert o.back is not None
    assert o.back.depart_at == "2027-02-01T18:45"
    assert o.back.arrive_at == "2027-02-01T20:20"
    assert o.back.airline == "Pobeda"
    assert o.back.flight_numbers == ["DP6824"]
    # На обратном плече багажа нет — суммарно без багажа
    assert o.baggage == "без багажа"
    assert baggage_state(o) is False
    line = offer_line(o)
    assert "12" in line and "туда 16:10→17:55" in line and "обратно 18:45→20:20" in line


def test_rejects_wrong_date_route_currency_and_deduplicates():
    good = {
        "duration": 95,
        "price": {"RUB": {"amount": 4781}},
        "segments": [
            _seg(
                dep_ap="SVO", dep_city="MOW", dep_date="25.01.2027", dep_time="07:00", dep_ts=1800849600,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="08:35", arr_ts=1800855300,
                carrier_code="DP", carrier_title="Pobeda", flight_number="201",
                duration_min=95, bag_piece=0,
            )
        ],
    }
    dup_cheaper = {**good, "price": {"RUB": {"amount": 4500}}}
    wrong_date = {
        **good,
        "segments": [
            _seg(
                dep_ap="SVO", dep_city="MOW", dep_date="26.01.2027", dep_time="07:00", dep_ts=1800936000,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="26.01.2027", arr_time="08:35", arr_ts=1800941700,
                carrier_code="DP", carrier_title="Pobeda", flight_number="201",
                duration_min=95, bag_piece=0,
            )
        ],
    }
    wrong_airport = {
        **good,
        "segments": [
            _seg(
                dep_ap="VKO", dep_city="MOW", dep_date="25.01.2027", dep_time="07:00", dep_ts=1800849600,
                arr_ap="LED", arr_city="LED", arr_city_title="Санкт-Петербург",
                arr_date="25.01.2027", arr_time="08:35", arr_ts=1800855300,
                carrier_code="DP", carrier_title="Pobeda", flight_number="201",
                duration_min=95, bag_piece=0,
            )
        ],
    }
    wrong_currency = {**good, "price": {"USD": {"amount": 50}}}

    # Поиск по конкретному аэропорту SVO отсекает VKO
    q = Query("SVO", "LED", date(2027, 1, 25))
    snap = _snap([good, dup_cheaper, wrong_date, wrong_airport, wrong_currency])
    assert parse_aviakassa.results_complete(snap)
    assert not parse_aviakassa.results_complete(Snapshot("https://www.aviakassa.com/avia/search", ""))
    offers = parse_aviakassa(snap, q)
    assert len(offers) == 1
    assert offers[0].price == 4500
    assert offers.skipped == 3
