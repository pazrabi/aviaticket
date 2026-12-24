"""Тесты API-источника Google Flights (SerpApi) без сетевых запросов."""
from __future__ import annotations

from datetime import date

import pytest

from avia import pipeline
from avia.config import Settings, SiteConfig, load_sites
from avia.guard import SearchGuard
from avia.models import Query
from avia.parsers.google_flights import (
    airport_ids,
    choose_gl,
    is_international,
    parse_google_flights,
    query_params,
)

SAMPLE_PAYLOAD = {
    "search_metadata": {
        "status": "Success",
        "google_flights_url": "https://www.google.com/travel/flights?hl=ru&gl=tr&curr=RUB&tfs=abc",
    },
    "search_parameters": {"currency": "RUB"},
    "best_flights": [
        {
            "price": 21235,
            "total_duration": 780,
            "type": "One way",
            "layovers": [{"duration": 475, "name": "Belgrade", "id": "BEG"}],
            "flights": [
                {
                    "departure_airport": {"id": "SVO", "time": "2027-01-25 04:00"},
                    "arrival_airport": {"id": "BEG", "time": "2027-01-25 05:15"},
                    "duration": 195,
                    "airplane": "Airbus A319",
                    "airline": "Air Serbia",
                    "flight_number": "JU 139",
                },
                {
                    "departure_airport": {"id": "BEG", "time": "2027-01-25 13:10"},
                    "arrival_airport": {"id": "IST", "time": "2027-01-25 17:00"},
                    "duration": 110,
                    "airplane": "Airbus A320",
                    "airline": "Air Serbia",
                    "flight_number": "JU 802",
                },
            ],
        }
    ],
    "other_flights": [
        {
            "price": 18500,
            "total_duration": 300,
            "type": "One way",
            "flights": [
                {
                    "departure_airport": {"id": "VKO", "time": "2027-01-25 10:20"},
                    "arrival_airport": {"id": "IST", "time": "2027-01-25 15:20"},
                    "duration": 300,
                    "airplane": "Boeing 737",
                    "airline": "Turkish Airlines",
                    "flight_number": "TK 414",
                }
            ],
        },
        {
            # Другая дата — должна быть отброшена
            "price": 9999,
            "total_duration": 300,
            "flights": [
                {
                    "departure_airport": {"id": "VKO", "time": "2027-01-26 10:20"},
                    "arrival_airport": {"id": "IST", "time": "2027-01-26 15:20"},
                    "airline": "Turkish Airlines",
                    "flight_number": "TK 414",
                }
            ],
        },
    ],
}


def test_airport_expansion_and_country_detection():
    assert airport_ids("MOW") == "DME,SVO,VKO,ZIA"
    assert airport_ids("IST") == "IST,SAW"
    assert airport_ids("SVO") == "SVO"
    assert not is_international(Query("MOW", "LED", date(2027, 1, 25)))
    assert not is_international(Query("SVO", "AER", date(2027, 1, 25)))
    assert is_international(Query("MOW", "IST", date(2027, 1, 25)))
    assert is_international(Query("ALA", "IST", date(2027, 1, 25)))
    assert choose_gl(Query("MOW", "IST", date(2027, 1, 25))) == "tr"
    assert choose_gl(Query("IST", "MOW", date(2027, 1, 25))) == "tr"
    assert choose_gl(Query("MOW", "LED", date(2027, 1, 25))) == "us"


def test_query_params_one_way_and_round_trip():
    q_ow = Query("MOW", "IST", date(2027, 1, 25), adults=2)
    p_ow = query_params(q_ow, "secret")
    assert p_ow["engine"] == "google_flights"
    assert p_ow["departure_id"] == "DME,SVO,VKO,ZIA"
    assert p_ow["arrival_id"] == "IST,SAW"
    assert p_ow["type"] == 2 and "return_date" not in p_ow
    assert p_ow["gl"] == "tr" and p_ow["currency"] == "RUB" and p_ow["adults"] == 2

    q_rt = Query("MOW", "IST", date(2027, 1, 25), return_date=date(2027, 2, 1))
    p_rt = query_params(q_rt, "secret")
    assert p_rt["type"] == 1 and p_rt["return_date"] == "2027-02-01"


def test_parse_google_flights_sorts_and_extracts_layovers():
    q = Query("MOW", "IST", date(2027, 1, 25))
    offers, page_url = parse_google_flights(SAMPLE_PAYLOAD, q)
    assert page_url == "https://www.google.com/travel/flights?hl=ru&gl=tr&curr=RUB&tfs=abc"
    assert len(offers) == 2
    assert offers[0].price == 18500
    assert offers[0].airline == "Turkish Airlines"
    assert offers[0].transfers == 0
    assert offers[0].flight_numbers == ["TK414"]
    assert offers[0].depart_at == "2027-01-25T10:20"
    assert offers[0].arrive_at == "2027-01-25T15:20"
    assert offers[0].duration == "5ч 00м"

    assert offers[1].price == 21235
    assert offers[1].transfers == 1
    assert offers[1].flight_numbers == ["JU139", "JU802"]
    assert offers[1].layovers == ["BEG, 7ч 55м"]
    assert offers[1].layover_times == [["2027-01-25T05:15", "2027-01-25T13:10"]]


def test_parse_roundtrip_and_formatting():
    from avia.formatting import offer_line

    q = Query("MOW", "IST", date(2027, 1, 25), return_date=date(2027, 2, 1))
    offers, _ = parse_google_flights(SAMPLE_PAYLOAD, q)
    assert len(offers) == 2
    assert offers[0].back is not None
    kept, dropped = pipeline.filter_wrong_dates(offers, q)
    assert len(kept) == 2 and dropped == 0
    line = offer_line(kept[0])
    assert "18" in line and "Turkish Airlines" in line and "None" not in line


def test_parse_empty_and_error_payloads():
    q = Query("MOW", "IST", date(2027, 1, 25))
    offers, url = parse_google_flights({"error": "Google Flights hasn't returned any results for this query."}, q)
    assert offers == [] and url.startswith("https://www.google.com/travel/flights")
    with pytest.raises(RuntimeError, match="SerpApi"):
        parse_google_flights({"error": "Invalid API key"}, q)


@pytest.mark.asyncio
async def test_pipeline_skips_google_flights_on_domestic_bg_or_missing_key(tmp_path, monkeypatch):
    gf_site = next(s for s in load_sites() if s.name == "google_flights")
    calls = []

    async def fake_fetch(q, api_key):
        calls.append((q.origin, q.destination))
        return parse_google_flights(SAMPLE_PAYLOAD, q)

    monkeypatch.setattr(pipeline, "fetch_google_flights", fake_fetch)

    # Без ключа — полностью пропускается
    s_no_key = Settings(sites=[gf_site], storage_dir=tmp_path, serpapi_key="", price_timeline=False)
    res0 = await pipeline.search(Query("MOW", "IST", date(2027, 1, 25)), s_no_key, priority=0, guard=SearchGuard())
    assert res0 == [] and calls == []

    # С ключом: внутренний рейс РФ — пропускается; фон/подписка на зарубежке — пропускается; живой зарубежный — идёт
    s_key = Settings(sites=[gf_site], storage_dir=tmp_path, serpapi_key="test-key", price_timeline=False)
    assert await pipeline.search(Query("MOW", "LED", date(2027, 1, 25)), s_key, priority=0, guard=SearchGuard()) == []
    assert await pipeline.search(Query("MOW", "IST", date(2027, 1, 25)), s_key, priority=2, guard=SearchGuard()) == []
    assert await pipeline.search(Query("MOW", "IST", date(2027, 1, 25)), s_key, priority=1, guard=SearchGuard()) == []
    assert calls == []

    live = await pipeline.search(Query("MOW", "IST", date(2027, 1, 25)), s_key, priority=0, guard=SearchGuard())
    assert len(live) == 1 and live[0].ok and live[0].site == "google_flights"
    assert len(live[0].offers) == 2 and live[0].offers[0].price == 18500
    assert calls == [("MOW", "IST")]
