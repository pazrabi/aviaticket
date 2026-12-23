"""Личная история хранит параметры запроса независимо от срока жизни выдачи."""

import sqlite3
from dataclasses import replace
from datetime import date, timedelta

import pytest

from avia import statedb
from avia.criteria import SearchCriteria
from avia.models import Query
from avia.subscriptions import RecentSearch, SubscriptionStore

TRIP = Query("LED", "MRV", date(2027, 1, 21))
FILTERS = SearchCriteria(
    max_transfers=0,
    max_duration_hours=8,
    depart_parts=frozenset({"night", "morning"}),
    arrive_parts=frozenset({"day"}),
    hour_cost=1000,
)


@pytest.mark.parametrize("back", [None, date(2027, 1, 28)])
def test_repeat_replaces_conditions_and_moves_to_top_after_restart(tmp_path, back):
    store = SubscriptionStore(tmp_path / "subscriptions.sqlite")
    trip = replace(TRIP, return_date=back)
    store.remember_search(42, trip, "any", SearchCriteria())
    old_id = store.recent_searches(42)[0].id
    other_trips = [
        replace(trip, origin="KZN"),
        replace(trip, destination="MOW"),
        replace(trip, depart=date(2027, 1, 22)),
        replace(trip, return_date=date(2027, 1, 30)),
        replace(trip, adults=2),
        replace(trip, currency="EUR"),
    ]
    for query in other_trips:
        store.remember_search(42, query, "without", SearchCriteria())

    store.remember_search(42, trip, "with", FILTERS)
    history = SubscriptionStore(store.path).recent_searches(42)
    assert history[0] == RecentSearch(history[0].id, trip, "with", FILTERS)
    assert history[0].id > history[1].id > old_id
    assert [entry.query for entry in history[1:]] == other_trips[::-1]
    assert store.list_active(42) == []


def test_limit_and_confirmation_apply_only_to_shown_searches_of_this_user(tmp_path):
    store = SubscriptionStore(tmp_path / "subscriptions.sqlite")
    store.remember_search(2, TRIP, "without", FILTERS)
    second = store.recent_searches(2)
    trips = [replace(TRIP, depart=TRIP.depart + timedelta(days=n)) for n in range(13)]
    for trip in trips:
        store.remember_search(1, trip, "any", SearchCriteria())
    shown = store.recent_searches(1)
    assert [entry.query for entry in shown] == trips[-10:][::-1]
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM recent_searches WHERE chat_id = 1").fetchone()[0] == 10

    # Повтор той же поездки между запросом очистки и нажатием «Да» должен остаться.
    store.remember_search(1, trips[-1], "with", FILTERS)
    store.clear_searches(1, shown[0].id)
    [latest] = store.recent_searches(1)
    assert latest.query == trips[-1] and latest.criteria == FILTERS
    store.clear_searches(1, latest.id)
    assert store.recent_searches(1) == []
    assert store.recent_searches(2) == second


def test_bad_row_does_not_hide_other_searches(tmp_path):
    store = SubscriptionStore(tmp_path / "subscriptions.sqlite")
    for n in (1, 2, 3, 4):
        store.remember_search(1, replace(TRIP, adults=n), "any", SearchCriteria())
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE recent_searches SET depart = 'broken' WHERE adults = 2")
        db.execute("UPDATE recent_searches SET criteria = '{' WHERE adults = 3")
        db.execute("UPDATE recent_searches SET return_date = '2027-01-19' WHERE adults = 4")
    [good] = store.recent_searches(1)
    assert good.query == TRIP


def test_single_db_export_reimport_and_no_id_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_SINGLE", "1")
    store = SubscriptionStore(statedb.db_path(tmp_path, "subscriptions"))
    store.remember_search(1, TRIP, "with", FILTERS)
    original = store.recent_searches(1)

    assert statedb.export_legacy(tmp_path)["subscriptions"]["recent_searches"] == 1
    monkeypatch.setenv("DB_SINGLE", "0")
    legacy = SubscriptionStore(statedb.db_path(tmp_path, "subscriptions"))
    assert legacy.recent_searches(1) == original
    legacy.clear_searches(1, original[0].id)

    monkeypatch.setenv("DB_SINGLE", "1")
    restored = SubscriptionStore(statedb.db_path(tmp_path, "subscriptions"))
    assert restored.recent_searches(1) == []
    restored.remember_search(1, TRIP, "any", SearchCriteria())
    assert restored.recent_searches(1)[0].id > original[0].id
