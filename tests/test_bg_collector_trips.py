"""Состав поездки в фоновом сборе и общий бюджет на запросы продавцам."""
import sqlite3
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from avia.bg_collector import BackgroundCollector
from avia.config import Settings
from avia.history import PriceHistory
from avia.models import Leg, Offer, Query, SiteResult
from avia.tp_recent import supported

TODAY = date(2026, 12, 25)
NOW = datetime(2026, 12, 25, 12).timestamp()


def collector(history, *, day=TODAY, search=None, **options):
    settings = Settings(sites=[], bg_collect=True, bg_collect_top_routes=0, **options)
    return BackgroundCollector(
        history, search or AsyncMock(return_value=[]), lambda: True, settings,
        clock=lambda: NOW + (day - TODAY).days * 86400, today=lambda: day,
    )


def test_each_horizon_covers_six_types_without_expanding_queue(tmp_path):
    history = PriceHistory(tmp_path / "history.sqlite")
    job = collector(history)
    queries = job.get_candidates(limit=1000)
    assert len(queries) == len(set(queries)) == 12 * 7
    assert len(queries) == job.active_pairs_count
    for horizon in job.s.bg_collect_horizons_days:
        group = [q for q in queries if (q.depart - TODAY).days == horizon]
        assert {(q.adults, bool(q.return_date)) for q in group} == {
            (1, False), (1, True), (2, False), (2, True), (3, False), (3, True),
        }
        assert sum(q.adults == 1 and not q.return_date for q in group) == 6
        assert all(q.return_date > q.depart for q in group if q.return_date)
        assert all(supported(q) == (q.adults == 1) for q in group)


def test_checked_trip_survives_restart_and_changing_route_list(tmp_path):
    path = tmp_path / "history.sqlite"
    history = PriceHistory(path)
    job = collector(history)
    q = next(q for q in job.get_candidates(100) if q.adults == 3 and q.return_date)
    history.mark_bg_slot_checked(q.origin, q.destination, q.depart, NOW, adults=q.adults, return_date=q.return_date)
    opts = {"bg_collect_seed_routes": [f"{q.origin}-{q.destination}"], "bg_collect_mixed_trips": False}
    assert q not in collector(PriceHistory(path), **opts).get_candidates(100)
    tomorrow = TODAY + timedelta(days=1)
    # Другая по размеру группа и другая дата возвращения не закрывают нужный замер.
    for i, other in enumerate((
        Query(q.origin, q.destination, q.depart, adults=2, return_date=q.return_date),
        Query(q.origin, q.destination, q.depart, adults=3, return_date=q.return_date + timedelta(days=1)),
    )):
        history.annotate(other, [SiteResult("a", True, [Offer("a", 14500, offer_id=str(i))])], now=NOW + 86000)
    assert q in collector(PriceHistory(path), day=tomorrow, **opts).get_candidates(100)
    history.annotate(q, [SiteResult("a", True, [Offer("a", 20000, offer_id="a")])], now=NOW + 86000)
    assert q not in collector(PriceHistory(path), day=tomorrow, **opts).get_candidates(100)
    # После вылета новые слоты получают состав из актуальных настроек.
    fresh = collector(PriceHistory(path), day=q.depart + timedelta(days=1), **opts).get_candidates(100)
    assert fresh and all(item.adults == 1 and item.return_date is None for item in fresh)


def test_upgrade_preserves_started_slots_and_reuses_unchecked_slots(tmp_path):
    path = tmp_path / "history.sqlite"
    departure = TODAY + timedelta(days=190)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE bg_collect_slots (
            origin TEXT, destination TEXT, horizon INTEGER, depart TEXT, last_checked_at REAL,
            PRIMARY KEY (origin, destination, horizon))""")
        db.executemany("INSERT INTO bg_collect_slots VALUES (?, ?, ?, ?, ?)", [
            ("MOW", "AER", 190, departure.isoformat(), NOW - 3600),
            ("MOW", "LED", 190, departure.isoformat(), None),
        ])
    history = PriceHistory(path)
    job = collector(history, bg_collect_horizons_days=[190])
    assert job.done_today == 1
    assert any(q.adults > 1 for q in job.get_candidates(100))
    tomorrow = collector(PriceHistory(path), day=TODAY + timedelta(days=1), bg_collect_horizons_days=[190])
    assert Query("MOW", "AER", departure) in tomorrow.get_candidates(100)
    assert tomorrow.done_today == 0


@pytest.mark.asyncio
async def test_failed_or_empty_search_spends_one_attempt_across_restart(tmp_path):
    path = tmp_path / "history.sqlite"
    search = AsyncMock(side_effect=[RuntimeError("недоступно"), [], []])
    opts = {"search": search, "bg_collect_max_per_day": 2}
    first = collector(PriceHistory(path), **opts)
    assert not await first.run_once()
    assert first.done_today == 1
    after = collector(PriceHistory(path), **opts)
    assert await after.run_once()
    assert after.done_today == 2
    assert not await first.run_once()  # второй экземпляр также связан общим лимитом
    assert not await collector(PriceHistory(path), **opts).run_once()
    assert search.await_count == 2
    assert await collector(PriceHistory(path), day=TODAY + timedelta(days=1), **opts).run_once()


@pytest.mark.asyncio
async def test_roundtrip_stores_group_total_and_discards_wrong_legs(tmp_path):
    history = PriceHistory(tmp_path / "history.sqlite")
    q = next(q for q in collector(history).get_candidates(100) if q.adults == 2 and q.return_date)
    correct = Leg(depart_at=f"{q.return_date}T14:00")
    results = [SiteResult("aviasales", True, [
        Offer("aviasales", 1),  # нет обратного билета
        Offer("aviasales", 2, back=Leg(depart_at=f"{q.depart}T12:00")),
        Offer("aviasales", 3, depart_at=f"{q.return_date}T14:00", back=correct),
        Offer("aviasales", 4, back=correct, currency="USD"),
        Offer("aviasales", 23450, back=correct),
    ])]
    job = collector(history, search=AsyncMock(return_value=results))
    job.get_candidates = lambda limit: [q]
    assert await job.run_once()
    row, = history.get_forecast_searches()
    assert (row["price"], row["adults"], row["return_date"], row["offers"]) == (23450, 2, q.return_date.isoformat(), 1)


def test_long_slots_progress_even_if_primary_slots_always_due(tmp_path):
    history = PriceHistory(tmp_path / "history.sqlite")
    opts = {"bg_collect_seed_routes": ["MOW-LED"], "bg_collect_horizons_days": [7, 190]}
    # До старта приоритет у коротких. На следующий день дальние входят в общую очередь.
    short = collector(history, **opts).get_candidates(2)
    for q in short:
        assert q.depart == TODAY + timedelta(days=7)
        history.mark_bg_slot_checked(q.origin, q.destination, q.depart, NOW, adults=q.adults, return_date=q.return_date)
    far = collector(history, day=TODAY + timedelta(days=1), **opts).get_candidates(2)
    assert [q.depart for q in far] == [TODAY + timedelta(days=190)] * 2


def test_stale_reservation_cannot_spend_a_second_attempt(tmp_path):
    history = PriceHistory(tmp_path / "history.sqlite")
    q = collector(history).get_candidates(1)[0]
    params = {
        "adults": q.adults, "return_date": q.return_date, "day": TODAY, "budget": 120,
        "recheck_seconds": 86400,
    }
    assert history.mark_bg_slot_checked(q.origin, q.destination, q.depart, NOW, **params) == 1
    assert history.mark_bg_slot_checked(q.origin, q.destination, q.depart, NOW + 1, **params) is None
    assert history.bg_attempts(TODAY) == 1


@pytest.mark.asyncio
async def test_concurrent_collection_reserves_different_slots_within_budget(tmp_path):
    import asyncio

    history = PriceHistory(tmp_path / "history.sqlite")
    calls = []

    async def collect(q):
        calls.append(q)
        await asyncio.sleep(0)
        return []

    job = collector(history, search=collect, bg_collect_max_per_day=4)
    completed = await asyncio.gather(*(job.run_once() for _ in range(8)))
    assert sum(completed) == len(set(calls)) == len(calls) == 4
    assert history.bg_attempts(TODAY) == 4
