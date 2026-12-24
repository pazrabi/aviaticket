"""Автономные проверки возраста цены и границы между подсказкой и билетами."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from avia import tp_preview, tp_recent, tp_research
from avia.bot import WaitMessageUpdater
from avia.config import Settings, load_settings
from avia.criteria import SearchCriteria
from avia.models import Offer, Query, SiteResult

NOW = datetime(2026, 12, 23, 21, 35, 49, tzinfo=timezone.utc)
TRIP = Query("MOW", "KUF", date(2027, 2, 16))
ROW = {
    "origin": "MOW", "destination": "KUF", "depart_date": "2027-02-16T13:55:00+03:00",
    "return_date": "", "trip_class": 0, "value": 3824, "number_of_changes": 0,
    "show_to_affiliates": True, "actual": True, "found_at": "2026-12-23T21:33:15Z",
}


def parse(*rows, q=TRIP, now=NOW):
    return tp_recent.parse_response({"success": True, "data": list(rows)}, q, now)


def test_observation_uses_discovery_time_and_exact_local_date():
    item, = parse({**ROW, "depart_date": "2027-02-16T00:01:00+03:00",
                   "found_at": "2026-12-24T00:33:15+03:00"})
    assert item.price == 3824 and (item.received_at - item.found_at).total_seconds() == 154
    assert tp_recent.freshest_price([item], NOW) == item
    assert tp_recent.freshest_price([item], NOW + timedelta(seconds=146)) is None
    assert not item.usable_at(NOW - timedelta(seconds=1), tp_recent.FEATURE_AGE)


def test_date_only_flight_does_not_imply_a_discovery_time_or_an_available_seat():
    q = replace(TRIP, return_date=date(2027, 2, 20))
    dates = {**ROW, "depart_date": "2027-02-16", "return_date": "2027-02-20"}
    item, = parse(dates, q=q)
    assert item.expires_at == datetime(2027, 2, 15, 10, tzinfo=timezone.utc)
    assert not parse({**dates, "return_date": "2027-02-19"}, q=q)
    assert not parse({**dates, "found_at": "2026-12-23"}, q=q)
    boundary = item.expires_at
    before = boundary - timedelta(seconds=1)
    near_departure = {**dates, "found_at": before.isoformat()}
    eligible, = parse(near_departure, q=q, now=before)
    assert eligible.deadline(tp_recent.PREVIEW_AGE) == boundary
    assert not parse(near_departure, q=q, now=boundary)


@pytest.mark.parametrize("changes", [
    {"origin": "SVO"}, {"destination": "LED"}, {"depart_date": "2027-02-15T13:55:00+03:00"},
    {"return_date": "2027-02-17T17:10:00+04:00"}, {"return_date": 0},
    {"found_at": None}, {"found_at": ""}, {"found_at": "2026-12-23T21:35:50Z"},
    {"found_at": "2026-12-23T21:33:15"}, {"found_at": "2026-12-18T17:56:58Z"},
    {"found_at": "2026-12-23T21:33:15+00:60"}, {"found_at": "2026-12-23T21:33:15+14:30"},
    {"found_at": "2026-12-21T21:35:49Z"}, {"found_at": "2026-12-23"},
    {"expires_at": NOW.isoformat()}, {"expires_at": "bad"}, {"trip_class": 1}, {"trip_class": False},
    {"value": 0}, {"value": -100}, {"value": float("nan")}, {"value": True}, {"value": 4000.5},
    {"show_to_affiliates": False}, {"actual": False}, {"actual": "true"}, {"currency": "USD"},
])
def test_uncertain_or_incompatible_rows_are_ignored(changes):
    assert not parse({**ROW, **changes})


def test_an_old_low_price_cannot_win_and_a_later_observation_cannot_leak():
    recent = parse(ROW)[0]
    older = parse({**ROW, "found_at": (NOW - timedelta(hours=12)).isoformat(), "value": 1300})[0]
    newer = replace(recent, price=800, received_at=NOW + timedelta(seconds=9))
    assert tp_recent.freshest_price([older, recent, newer], NOW) == recent
    assert tp_recent.freshest_price([older, newer], NOW) is None
    assert older.usable_at(NOW, tp_recent.FEATURE_AGE)
    assert not older.usable_at(NOW + timedelta(hours=36), tp_recent.FEATURE_AGE)
    assert not parse({k: v for k, v in ROW.items() if k != "found_at"})


def test_earlier_expiry_and_round_trip():
    q = replace(TRIP, return_date=date(2027, 2, 20))
    record = {**ROW, "return_date": "2027-02-20T20:50:00+04:00",
              "expires_at": (NOW + timedelta(seconds=15)).isoformat()}
    item, = parse(record, q=q)
    assert item.deadline(tp_recent.PREVIEW_AGE) == NOW + timedelta(seconds=15)
    assert not parse(ROW, q=q)
    assert not parse({**record, "return_date": "2027-02-21T00:10:00+04:00"}, q=q)
    params = tp_recent.query_params(q)
    assert params["trip_duration"] == 4 and params["one_way"] == "false"
    assert params["period_type"] == "day" and params["beginning_of_period"] == "2027-02-16"


@pytest.mark.parametrize("bad", [None, [], {"success": False, "data": [ROW]},
                                 {"success": True, "data": [None, 42, {}]},
                                 {"success": True, "currency": "USD", "data": [ROW]}])
def test_bad_response(bad):
    assert not tp_recent.parse_response(bad, TRIP, NOW)


@pytest.mark.asyncio
async def test_query_is_bounded_and_token_never_in_url(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["X-Access-Token"] == "test-key"
        assert "test-key" not in str(request.url)
        assert str(request.url).startswith(tp_recent.ENDPOINT + "?")
        return httpx.Response(200, json={"success": True, "data": []})

    client = httpx.AsyncClient
    monkeypatch.setattr(tp_recent.httpx, "AsyncClient",
                        lambda **opts: client(transport=httpx.MockTransport(handler), **opts))
    assert not await tp_recent.fetch(TRIP, "test-key")
    assert not await tp_recent.fetch(replace(TRIP, adults=2), "test-key")
    assert not await tp_recent.fetch(TRIP, "")
    assert len(requests) == 1


def updater():
    return WaitMessageUpdater(SimpleNamespace(call=AsyncMock()), 1, 42, [SimpleNamespace(name="tutu")],
                              "Москва → Самара", "Поиск")


@pytest.mark.asyncio
async def test_preview_does_not_overwrite_live_prices_or_wait_past_deadline():
    target = updater()
    assert not await target.show_preview("подсказка", valid_until=time.time() - 3)
    assert await target.show_preview("подсказка", valid_until=time.time() + 0.1)
    assert "подсказка" in target.last_rendered_text
    await asyncio.wait_for(target._preview_timer, 1)
    assert "подсказка" not in target.last_rendered_text and target._preview_timer is None
    assert await target.show_preview("подсказка", valid_until=time.time() + 90)
    await target.on_site_done(SiteResult("tutu", True, [Offer("tutu", 5000)]))
    assert "подсказка" not in target.last_rendered_text and target._preview_timer is None
    assert not await target.show_preview("подсказка", valid_until=time.time() + 90)
    await target.flush()


@pytest.mark.asyncio
async def test_filtered_preview_has_no_fallback_to_untimed_cache(monkeypatch):
    api = AsyncMock(return_value=[])
    legacy = AsyncMock(side_effect=AssertionError("untimed price"))
    monkeypatch.setattr(tp_recent, "fetch", api)
    monkeypatch.setattr(tp_preview.travelpayouts, "fetch_travelpayouts", legacy)
    settings = Settings(sites=[], tp_preview=True, tp_preview_fresh_only=True, tp_token="test")
    target = updater()

    async def preview(criteria=None):
        return await tp_preview.run_preview(target, TRIP, criteria or SearchCriteria(), settings, time.monotonic(), 1)

    assert await preview(SearchCriteria(max_transfers=0)) is None
    target.baggage_mode = "with"
    assert await preview() is None
    target.baggage_mode = "any"
    assert not api.called
    assert await preview() is None
    now = datetime.now(timezone.utc)
    api.return_value = [tp_recent.Observation(TRIP, 1000, now - timedelta(minutes=6), now)]
    assert await preview() is None
    api.return_value = [tp_recent.Observation(TRIP, 4000, now - timedelta(minutes=2), now)]
    result = await preview()
    assert result.min_price == 4000 and "кэш Авиасейлс" in target.last_rendered_text
    assert not target.results_by_site
    await target.flush()
    assert target._preview_timer is None and not target.preview_line and not legacy.called


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "shown", "unsupported", "no_match", "not_fresh", "not_shown", "timeout",
    "http_429", "error", "cancelled",
])
async def test_fresh_preview_reports_one_anonymous_outcome(monkeypatch, caplog, outcome):
    caplog.set_level("INFO", logger="avia.tp_preview")
    target = updater()
    now = datetime.now(timezone.utc)
    found = now - timedelta(seconds=300 if outcome == "not_fresh" else 10)
    items = [] if outcome == "no_match" else [tp_recent.Observation(TRIP, 3824, found, now)]
    fetch = AsyncMock(return_value=items)
    if outcome == "unsupported":
        target.baggage_mode = "with"
    elif outcome == "not_shown":
        target.message_id = None
    elif outcome == "timeout":
        fetch.side_effect = httpx.ReadTimeout("sensitive")
    elif outcome == "http_429":
        fetch.side_effect = httpx.HTTPStatusError(
            "sensitive", request=httpx.Request("GET", "https://example.org/MOW"), response=httpx.Response(429)
        )
    elif outcome == "error":
        fetch.side_effect = ValueError("sensitive")
    elif outcome == "cancelled":
        fetch.side_effect = asyncio.CancelledError
    monkeypatch.setattr(tp_recent, "fetch", fetch)
    settings = Settings(sites=[], tp_preview=True, tp_preview_fresh_only=True, tp_token="sensitive")
    preview = tp_preview.run_preview(target, TRIP, SearchCriteria(), settings, time.monotonic(), 12345678)
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await preview
    else:
        assert (await preview is not None) == (outcome == "shown")
    await target.flush()
    assert fetch.await_count == int(outcome != "unsupported")
    assert [r.getMessage() for r in caplog.records if r.name == "avia.tp_preview"] == [
        f"tp_preview mode=fresh outcome={outcome}"
    ]


def test_flag_is_opt_in(monkeypatch):
    monkeypatch.setenv("TP_PREVIEW_FRESH_ONLY", "0")
    assert not load_settings().tp_preview_fresh_only
    monkeypatch.setenv("TP_PREVIEW_FRESH_ONLY", "1")
    assert load_settings().tp_preview_fresh_only


def test_feature_archive_preserves_first_sighting_and_excludes_future_information(tmp_path):
    row, = parse(ROW)
    delayed = replace(row, received_at=NOW + timedelta(minutes=45))
    cheaper = replace(row, found_at=NOW - timedelta(seconds=5), received_at=NOW + timedelta(minutes=5), price=2999)
    expired = replace(row, found_at=NOW - timedelta(days=4), price=500)
    store = tp_research.ObservationArchive(tmp_path)
    store.record([delayed, row, cheaper, expired, delayed, row])
    assert store.features_at(TRIP, NOW - timedelta(seconds=1)) is None
    assert store.features_at(TRIP, NOW) == {
        "tp_samples": 1, "tp_last_rub": 3824, "tp_min_rub": 3824, "tp_age_seconds": 154,
    }
    assert store.features_at(TRIP, NOW + timedelta(minutes=5)) == {
        "tp_samples": 2, "tp_last_rub": 2999, "tp_min_rub": 2999, "tp_age_seconds": 305,
    }
    assert store.features_at(replace(TRIP, return_date=date(2027, 2, 20)), NOW) is None
    assert store.features_at(TRIP, NOW + timedelta(hours=48)) is None
    assert [p.name for p in tmp_path.iterdir()] == ["aviasales_observations.sqlite"]
    with pytest.raises(ValueError):
        store.features_at(TRIP, NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        store.features_at(replace(TRIP, adults=2), NOW)


def test_reference_does_not_change_live_outcome_or_use_group_prices(tmp_path):
    store = tp_research.ObservationArchive(tmp_path)
    one = parse(ROW)[0]
    with pytest.raises(ValueError):
        store.record([one, replace(one, query=replace(TRIP, adults=2))])
    assert store.features_at(TRIP, NOW) is None
