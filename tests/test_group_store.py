"""Поездки беседы используют общую очередь проверок и независимые права, отметки и цены."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest

from avia import statedb
from avia.clouds.tracking import flight_filter
from avia.criteria import SearchCriteria
from avia.group_store import GroupStore
from avia.models import Leg, Offer, OfferAlt, Query
from avia.subscriptions import SubscriptionStore

QUERY = Query("MOW", "AER", date(2027, 5, 17), 2, return_date=date(2027, 5, 30))
OFFER = Offer(
    "test",
    42_000,
    airline="Test",
    depart_time="10:15",
    arrive_time="13:40",
    transfers=0,
    offer_id="first",
    url="https://example.org/ticket",
    url_is_direct=True,
    alts=[OfferAlt("other", 42_500, url="https://example.org/offer")],
    back=Leg(airline="Test", depart_time="20:10", arrive_time="23:30", transfers=0),
)
CRITERIA = SearchCriteria(max_transfers=0, depart_parts=frozenset({"morning", "day"}))


@pytest.fixture
def store(tmp_path):
    return GroupStore(SubscriptionStore(tmp_path / "subscriptions.sqlite"))


def create(store, **kwargs):
    params = {
        "chat_id": -5,
        "thread_id": 0,
        "owner_id": 44,
        "query": QUERY,
        "baggage_mode": "with",
        "criteria": CRITERIA,
        "flight_filter": "",
        "offer": OFFER,
        "now": 250,
    }
    return store.create(**{**params, **kwargs})


def test_group_and_personal_subscriptions_share_checks_but_not_data(store):
    personal = store.subs.create(44, QUERY, "with", CRITERIA)
    route = create(store)
    flight = create(store, flight_filter=flight_filter(OFFER))
    assert flight.sub.flight_filter and flight.sub.id != route.sub.id
    assert flight.sub.group_key() == route.sub.group_key() == personal.group_key()
    assert flight.sub.notification_mode == "drop"
    assert flight.sub.criteria == CRITERIA and flight.sub.baggage_mode == "with"
    assert flight.sub.query() == QUERY and flight.offer == OFFER
    assert flight.sub.last_checked_at == flight.observed_at == 250
    assert flight.sub.min_price == flight.baseline == OFFER.price
    assert store.subs.price_series(flight.sub.id, 0) == [(250, OFFER.price)]
    assert store.get(personal.id) is None
    with pytest.raises(ValueError):
        store.deactivate(personal.id)
    assert store.subs.list_active(44) == [personal]
    assert not store.subs.recent_searches(44)
    assert store.subs.due(250, QUERY.depart) == [personal]
    assert len(store.subs.due(250 + 7200, QUERY.depart)) == 3


def test_duplicate_is_not_adopted_and_limit_includes_other_topics(store):
    original = create(store)
    with pytest.raises(ValueError, match="уже отслеживается"):
        create(store, owner_id=77)
    assert store.get(original.sub.id).owner_id == 44
    other = create(store, thread_id=99)
    create(store, baggage_mode="any")
    assert store.list_active(-5, 99) == [other]
    with pytest.raises(ValueError, match="3 поездки"):
        create(store, thread_id=100)
    assert create(store, chat_id=-6).owner_id == 44
    store.deactivate(original.sub.id)
    assert create(store, thread_id=100).thread_id == 100


def test_atomic_limit_across_concurrent_requests(store):
    def try_add(thread):
        try:
            return create(store, thread_id=thread).sub.id
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        added = list(pool.map(try_add, range(6)))
    assert len([item for item in added if item]) == store.subs.count_active(-5) == 3


@pytest.mark.parametrize(
    "changes",
    [
        {"chat_id": 45},
        {"owner_id": -4},
        {"thread_id": -3},
        {"query": replace(QUERY, currency="USD")},
        {"offer": replace(OFFER, price=0)},
        {"offer": replace(OFFER, currency="EUR")},
        {"baggage_mode": "bad"},
    ],
)
def test_invalid_create_never_leaves_a_subscription(store, changes):
    with pytest.raises(ValueError):
        create(store, **changes)
    with sqlite3.connect(store.subs.path) as db:
        assert db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM group_trips").fetchone()[0] == 0


def test_unavailable_offer_preserves_last_good_price_and_graph(store):
    sid = create(store).sub.id
    new = replace(OFFER, price=41_500, offer_id="second")
    store.observe(sid, new, 260, OFFER.price)
    store.observe(sid, None, 270, OFFER.price)
    trip = store.get(sid)
    assert not trip.available and trip.offer == new and trip.observed_at == 260
    assert trip.sub.min_price == new.price and trip.sub.last_checked_at == 270
    assert trip.baseline == OFFER.price
    store.observe(sid, OFFER, 265, OFFER.price)
    assert store.get(sid) == trip
    assert store.subs.price_series(sid, 0) == [(250, OFFER.price), (260, new.price)]
    store.observe(sid, OFFER, 280, OFFER.price)
    assert store.get(sid).available and store.get(sid).sub.min_price == new.price


def test_purchase_is_idempotent_limited_and_reversible(store):
    sid = create(store).sub.id
    for _ in range(2):
        store.purchase(sid, 81, "Игнат\n<И.>", True)
    store.purchase(sid, 82, "Аня", True)
    with pytest.raises(ValueError, match="Все пассажиры"):
        store.purchase(sid, 83, "Иван", True)
    assert store.get(sid).buyers == {81: "Игнат <И.>", 82: "Аня"}
    for _ in range(2):
        store.purchase(sid, 81, "Игнат", False)
    assert store.get(sid).buyers == {82: "Аня"}
    assert store.get(sid).sub.query() == QUERY


def test_confirming_delivery_updates_baseline_without_extra_price(store):
    sid = create(store).sub.id
    store.observe(sid, replace(OFFER, price=38_000), 270, OFFER.price)
    assert store.get(sid).baseline == OFFER.price
    store.set_baseline(sid, 38_000)
    assert store.get(sid).baseline == 38_000
    assert store.subs.price_series(sid, 0) == [(250, OFFER.price), (270, 38_000)]


def test_filters_change_preserves_people_and_budget_and_restarts_price_series(store):
    sid = create(store, flight_filter=flight_filter(OFFER)).sub.id
    store.set_message(sid, 44)
    store.update_settings(sid, "budget", 38_000)
    store.purchase(sid, 81, "Аня", True)
    store.update_filters(sid, "with", CRITERIA)
    assert store.subs.price_series(sid, 0)
    store.update_filters(sid, "any", SearchCriteria())
    trip = GroupStore(SubscriptionStore(store.subs.path)).get(sid)
    assert trip.message_id == 44 and trip.owner_id == 44 and trip.buyers == {81: "Аня"}
    assert trip.sub.flight_filter == flight_filter(OFFER)
    assert trip.sub.baggage_mode == "any" and trip.sub.criteria.is_default()
    assert trip.sub.notification_mode == "budget" and trip.sub.threshold == 38_000
    assert trip.offer is None and not trip.available and trip.baseline is None
    assert trip.sub.min_price is None and trip.observed_at is None and trip.sub.last_checked_at is None
    assert store.subs.price_series(sid, 0) == []
    assert store.subs.due(251, QUERY.depart) == [trip.sub]
    store.observe(sid, OFFER, 252, OFFER.price)
    assert store.get(sid).available and store.get(sid).sub.min_price == OFFER.price


def test_conflicting_filters_and_invalid_settings_do_not_mutate_trip(store):
    create(store)
    other = create(store, baggage_mode="any")
    with pytest.raises(ValueError, match="уже отслеживается"):
        store.update_filters(other.sub.id, "with", CRITERIA)
    for mode, threshold in (("bad", None), ("budget", None), ("budget", -1)):
        with pytest.raises(ValueError):
            store.update_settings(other.sub.id, mode, threshold)
    assert store.get(other.sub.id) == other
    for mode in ("silent", "changes", "drop"):
        store.update_settings(other.sub.id, mode, None)
        assert store.get(other.sub.id).sub.notification_mode == mode


def test_migration_removal_and_expiry_do_not_cross_chats(store):
    one = create(store)
    two = create(store, thread_id=23)
    three = create(store, chat_id=-3)
    for trip in (one, two, three):
        store.set_message(trip.sub.id, 14)
        store.purchase(trip.sub.id, 81, "Аня", True)
    store.migrate(-5, -1005)
    store.migrate(-5, -1005)
    assert not store.list_active(-5, 0)
    (moved,) = store.list_active(-1005, 23)
    assert moved.message_id is None and moved.sub.id == two.sub.id and moved.buyers == {81: "Аня"}
    store.remove_chat(-1005)
    assert store.get(one.sub.id) is None and store.get(two.sub.id) is None
    assert store.get(three.sub.id).message_id == 14
    with pytest.raises(ValueError):
        store.purchase(one.sub.id, 1, "Мария", True)
    assert store.subs.expire_past(QUERY.return_date) == 1
    with sqlite3.connect(store.subs.path) as db:
        assert db.execute("SELECT COUNT(*) FROM group_buyers").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM subscription_cards").fetchone()[0] == 0


def test_group_data_survives_single_db_export_and_reimport(tmp_path, monkeypatch):
    def open_store():
        return GroupStore(SubscriptionStore(statedb.db_path(tmp_path, "subscriptions")))

    monkeypatch.setenv("DB_SINGLE", "1")
    original = open_store()
    sid = create(original).sub.id
    original.set_message(sid, 44)
    original.purchase(sid, 81, "Аня", True)
    trip = original.get(sid)
    assert statedb.export_legacy(tmp_path)["subscriptions"]["group_buyers"] == 1
    monkeypatch.setenv("DB_SINGLE", "0")
    with sqlite3.connect(statedb.db_path(tmp_path, "subscriptions")) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='group_trip_ended'"
        ).fetchone()
    assert open_store().get(sid) == trip
    monkeypatch.setenv("DB_SINGLE", "1")
    with sqlite3.connect(statedb.db_path(tmp_path, "subscriptions")) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='group_trip_ended'"
        ).fetchone()
    restored = open_store()
    assert restored.get(sid) == trip
    restored.deactivate(sid)
    with sqlite3.connect(restored.subs.path) as db:
        assert db.execute("SELECT COUNT(*) FROM group_buyers").fetchone()[0] == 0
