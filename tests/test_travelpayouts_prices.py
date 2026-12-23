"""Контракт API данных. Ответы без обращения в сеть."""
from datetime import date

import pytest

from avia.criteria import SearchCriteria
from avia.models import Query
from avia.parsers.travelpayouts import parse_prices_for_dates, search_url
from avia.tp_preview import cheapest, preview_line

ONE = Query("MOW", "LED", date(2027, 1, 27))
RT = Query("MOW", "LED", ONE.depart, return_date=date(2027, 1, 30))
OUT = {
    "origin": "MOW", "origin_airport": "SVO", "destination": "LED",
    "departure_at": "2027-01-27T00:05:00+03:00", "price": 3700,
    "transfers": 0, "duration": 85,
}
ROUND = {
    **OUT, "return_at": "2027-01-30T21:40:00+03:00", "price": 7600, "duration": 230,
    "duration_to": 85, "duration_back": 145, "return_transfers": 1,
}


def prices(*records, q=ONE, currency="rub"):
    return parse_prices_for_dates({"success": True, "data": list(records), "currency": currency}, q)


@pytest.mark.parametrize("change", [
    {"origin": "KZN", "origin_airport": "KZN"}, {"destination": "KZN"},
    {"departure_at": "2027-01-26T23:59:00+03:00"}, {"departure_at": "invalid"},
    {"return_at": ROUND["return_at"]}, {"currency": "USD"}, {"price": "Infinity"}, {"price": False},
])
def test_unrelated_or_invalid_row_does_not_hide_correct_offer(change):
    correct, = prices(None, {**OUT, **change}, OUT)
    assert correct.price == 3700 and correct.depart_time == "00:05"
    assert "48 ч" in preview_line(correct)


def test_currency_and_airport():
    assert prices(OUT, currency="usd") == []
    assert prices(OUT, q=Query("SVO", "LED", ONE.depart))
    assert not prices(OUT, q=Query("DME", "LED", ONE.depart))
    assert cheapest(prices(OUT), Query("MOW", "LED", ONE.depart, currency="KZT"), SearchCriteria()) is None


def test_round_trip_requires_correct_return_and_filters_both_legs():
    assert not prices(OUT, {**ROUND, "return_at": "2027-01-29T23:50:00+03:00"}, q=RT)
    offers = prices(ROUND, q=RT)
    assert cheapest(offers, RT, SearchCriteria(max_transfers=0)) is None
    assert cheapest(offers, RT, SearchCriteria(max_duration_hours=2)) is None
    best = cheapest(offers, RT, SearchCriteria(max_transfers=1, max_duration_hours=3))
    assert best and best.price == 7600 and best.url == search_url(RT)
    assert best.url.endswith("/MOW2701LED30011")


def test_provider_error_body_is_private():
    with pytest.raises(RuntimeError) as err:
        parse_prices_for_dates({"success": False, "error": "sensitive request parameters"}, ONE)
    assert "sensitive" not in str(err.value)
