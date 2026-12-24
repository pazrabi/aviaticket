"""Поездка в беседе, безопасные ссылки и правило изменения цены на 3%."""

from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from avia.clouds.tracking import flight_filter
from avia.criteria import SearchCriteria
from avia.group_cards import alert, card, next_baseline, ticket
from avia.group_store import GroupStore, GroupTrip
from avia.models import Leg, Offer, OfferAlt
from avia.subscriptions import Subscription, SubscriptionStore


@pytest.fixture
def trip():
    sub = Subscription(17, -10001, "MOW", "AER", date(2027, 5, 17), adults=4, notification_mode="drop")
    offer = Offer(
        "aviasales",
        40_000,
        airline="Россия",
        depart_time="10:40",
        arrive_time="14:25",
        flight_numbers=["FV 1"],
        baggage="с багажом",
        transfers=0,
        url="https://example.org/flight?x=1&y=2",
        url_is_direct=True,
    )
    observed = datetime(2027, 4, 7, 21, 15, tzinfo=timezone.utc).timestamp()
    return GroupTrip(
        sub,
        9865,
        0,
        123,
        {9865: "Юля", 3456: "Лёша & <j>"},
        offer,
        observed,
        True,
        40_000,
    )


def test_shared_card(trip):
    sub = replace(trip.sub, threshold=37_000, criteria=SearchCriteria(depart_parts={"morning"}))
    html, keyboard = card(replace(trip, sub=sub))
    text = html.replace("\xa0", " ")
    assert "Москва → Сочи" in text and "17 мая 2027" in text
    assert "Весь маршрут" in text and "утром" in text
    assert "40 000 ₽ за 4 чел." in text and "в среднем 10 000 ₽" in text
    assert "10:40 → 14:25 · прямой · FV 1" in text and "с багажом" in text
    assert "8 апр, 00:15 мск" in text and "37 000 ₽" in text
    assert "Юля, Лёша &amp; &lt;j&gt;" in text and "9865" not in text and "осталось 2" in text
    assert "https" not in text
    assert [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row] == [
        "grp:ticket:17",
        "grp:chart:17",
        "grp:refresh:17",
        "grp:buy:17",
        "grp:settings:17",
        "grp:list",
    ]


def test_pinned_round_trip_and_everyone_bought(trip):
    back = Leg(
        depart_time="23:45",
        arrive_time="03:10",
        arrive_at="2028-01-07T03:10",
        transfers=1,
        flight_numbers=["A <1>", "B 2"],
    )
    offer = replace(trip.offer, back=back)
    sub = replace(
        trip.sub,
        depart=date(2027, 12, 31),
        return_date=date(2028, 1, 6),
        adults=2,
        flight_filter=flight_filter(offer),
        notification_mode="silent",
    )
    html, _ = card(replace(trip, offer=offer, sub=sub))
    assert "Москва ⇄ Сочи" in html and "31 дек 2027 – 6 янв 2028" in html
    assert "Выбранный рейс" in html and "Обратно 23:45 → 03:10+1 · 1 пересадка" in html
    assert "A &lt;1&gt;" in html and "все в сборе" in html and "Без уведомлений" in html


def test_no_stale_seller(trip):
    stale = replace(trip, available=False)
    html, _ = card(stale)
    assert "Сейчас нет" in html and "Последняя цена" in html and "8 апр" in html
    text, markup = ticket(stale)
    assert "Сейчас нет" in text and "example.org" not in str(markup)
    assert "grp:refresh:17" in str(markup) and "grp:show:17" in str(markup)
    empty, _ = card(replace(stale, offer=None, observed_at=None))
    assert "Проверяем цены" in empty and "Последняя цена" not in empty


def test_ticket_contains_only_safe_links(trip):
    variants = [
        OfferAlt("tutu", 40_100, url="https://example.org/other"),
        OfferAlt("bad", 40_500, url="javascript:bad"),
        OfferAlt("bad", 40_600, url="https://example.org@bad.org"),
        OfferAlt("bad", 40_700, url="https://[bad.org"),
        OfferAlt("bad", 40_800, url="https://example.org/\nbad"),
    ]
    text, markup = ticket(replace(trip, offer=replace(trip.offer, alts=variants)))
    assert "FV 1" in text and "bad" not in text and "8 апр, 00:15 мск" in text
    assert [b["url"] for r in markup["inline_keyboard"] for b in r if "url" in b] == [
        trip.offer.url,
        variants[0].url,
    ]
    assert markup["inline_keyboard"][-1][0]["callback_data"] == "grp:show:17"


@pytest.mark.parametrize(
    "mode,price,sent",
    [
        ("drop", 38_801, False),
        ("drop", 38_800, True),
        ("drop", 41_200, False),
        ("changes", 41_199, False),
        ("changes", 41_200, True),
        ("changes", 38_800, True),
        ("budget", 30_000, False),
        ("silent", 30_000, False),
    ],
)
def test_strict_three_percent_boundary(trip, mode, price, sent):
    trip = replace(trip, sub=replace(trip.sub, notification_mode=mode))
    candidate = replace(trip.offer, price=price)
    assert bool(alert(trip, candidate)) == sent
    latest = replace(trip, baseline=next_baseline(trip, candidate), offer=candidate)
    assert alert(latest, candidate) is None


@pytest.mark.parametrize("mode", ["drop", "changes", "budget", "silent"])
def test_budget_crossing_happens_once_and_rearms(trip, mode):
    trip = replace(trip, sub=replace(trip.sub, threshold=39_900, notification_mode=mode))
    for price, crossed in (
        (39_900, True),
        (39_800, False),
        (40_000, False),
        (39_899, True),
    ):
        candidate = replace(trip.offer, price=price)
        text = alert(trip, candidate)
        if crossed and mode != "silent":
            assert "в пределах бюджета" in text
        else:
            assert text is None
        trip = replace(trip, baseline=next_baseline(trip, candidate), offer=candidate)


def test_drop_compares_with_high_and_shows_changed_flight(trip):
    first = replace(trip, baseline=None)
    assert alert(first, trip.offer) is None
    assert next_baseline(first, trip.offer) == 40_000
    high = replace(trip.offer, price=41_000)
    trip = replace(trip, offer=high, baseline=next_baseline(trip, high))
    small = replace(high, price=40_000)
    assert not alert(trip, small)
    trip = replace(trip, offer=small, baseline=next_baseline(trip, small))
    assert trip.baseline == 41_000
    lowered = replace(small, price=39_000, flight_numbers=["FV 2"], baggage="без багажа")
    text = alert(trip, lowered).replace("\xa0", " ")
    assert "Изменился рейс" in text and "FV 2" in text and "без багажа" in text
    assert "Экономия 2 000 ₽ за 4 чел." in text and "в среднем 500 ₽" in text


def test_reloaded_trip_renders_alternatives_and_keeps_budget_crossing(tmp_path, trip):
    path = tmp_path / "subscriptions.sqlite"
    store = GroupStore(SubscriptionStore(path))
    alternative = OfferAlt("tutu", 40_100, url="https://example.org/other")
    offer = replace(trip.offer, alts=[alternative])
    created = store.create(
        -10001, 0, 9865, trip.sub.query(), "any", SearchCriteria(), "", offer, trip.observed_at
    )
    store.purchase(created.sub.id, 9865, "Антон", True)
    store.update_settings(created.sub.id, "budget", 39_999)
    current = GroupStore(SubscriptionStore(path)).get(created.sub.id)
    assert "Антон" in card(current)[0]
    assert ticket(current)[1]["inline_keyboard"][1][0]["url"] == alternative.url
    crossing = alert(current, replace(offer, price=39_999)).replace("\xa0", " ")
    assert "до 39 999 ₽" in crossing and "в среднем 0,25 ₽" in crossing
