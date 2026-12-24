from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from avia import bot, tp_collect, tp_preview, tp_recent
from avia.criteria import SearchCriteria
from avia.models import Query
from avia.tp_research import ObservationArchive

TRIP = Query("MOW", "LED", date.today() + timedelta(days=6))


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(tp_collect, "_resume_at", 0.0)
    return SimpleNamespace(
        tp_token="test-token", tp_preview=True, tp_preview_fresh_only=True,
        forecast_enabled=True, forecast_tp=True, forecast_dir=tmp_path / "forecast",
    )


def observation(age, price=3500):
    now = datetime.now(timezone.utc)
    return tp_recent.Observation(TRIP, price, now - timedelta(seconds=age), now)


def preview(settings, target):
    return tp_preview.run_preview(target, TRIP, SearchCriteria(), settings, time.monotonic(), 1)


async def finish_writes():
    await asyncio.gather(*tp_collect._writes)


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [True, False])
async def test_same_response_feeds_archive_and_strict_preview(monkeypatch, settings, fresh):
    rows = [observation(300), observation(48 * 3600 - 20, 3200), observation(48 * 3600, 1000)]
    if fresh:
        rows.append(observation(30, 4000))
    api = AsyncMock(return_value=rows)
    monkeypatch.setattr(tp_recent, "fetch", api)
    target = SimpleNamespace(show_preview=AsyncMock(return_value=True))
    result = await preview(settings, target)
    await finish_writes()
    api.assert_awaited_once_with(TRIP, settings.tp_token)
    if fresh:
        assert result.min_price == 4000
        target.show_preview.assert_awaited_once()
    else:
        assert result is None
        target.show_preview.assert_not_awaited()
    store = ObservationArchive(settings.forecast_dir)
    features = store.features_at(TRIP, datetime.now(timezone.utc))
    assert features["tp_samples"] == 2 + int(fresh)
    assert features["tp_min_rub"] == 3200
    assert [p.name for p in settings.forecast_dir.iterdir()] == ["aviasales_observations.sqlite"]


@pytest.mark.asyncio
async def test_background_records_without_preview_and_deduplicates(monkeypatch, settings):
    settings.tp_preview = False
    api = AsyncMock(return_value=[observation(6 * 3600)])
    monkeypatch.setattr(tp_recent, "fetch", api)
    assert await tp_collect.collect_background(settings, TRIP) == 1
    assert await tp_collect.collect_background(settings, TRIP) == 1
    assert api.await_count == 2
    store = ObservationArchive(settings.forecast_dir)
    assert store.features_at(TRIP, datetime.now(timezone.utc))["tp_samples"] == 1


@pytest.mark.asyncio
async def test_bot_finishes_site_search_before_api_and_keeps_results_separate(monkeypatch, settings):
    settings.storage_dir = settings.forecast_dir.parent
    app = SimpleNamespace(s=settings, _bg_sem=asyncio.Semaphore(1), _bg_tasks=set(), _record_metrics=Mock())
    release = asyncio.Event()

    async def delayed_api(q, token):
        assert q == TRIP and token == settings.tp_token
        await release.wait()
        return [observation(700)]

    sites = [object()]
    monkeypatch.setattr(tp_recent, "fetch", delayed_api)
    monkeypatch.setattr(bot, "_search_call", AsyncMock(return_value=sites))
    try:
        assert await asyncio.wait_for(bot.Bot._bg_search(app, TRIP), 1) is sites
        app._record_metrics.assert_called_once_with("bg", sites)
        assert len(app._bg_tasks) == 1 and not settings.forecast_dir.exists()
    finally:
        release.set()
        await asyncio.gather(*app._bg_tasks)
    assert not app._bg_tasks and len(sites) == 1
    store = ObservationArchive(settings.forecast_dir)
    assert store.features_at(TRIP, datetime.now(timezone.utc))["tp_samples"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["forecast_tp", "forecast_enabled", "tp_token", "forecast_dir"])
async def test_requires_opt_in_and_token(monkeypatch, settings, flag):
    archive = settings.forecast_dir
    setattr(settings, flag, None)
    api = AsyncMock(return_value=[observation(20)])
    monkeypatch.setattr(tp_recent, "fetch", api)
    assert await tp_collect.collect_background(settings, TRIP) is None
    api.assert_not_awaited()
    tp_collect.record_preview(settings, api.return_value)
    await finish_writes()
    assert not archive.exists()


@pytest.mark.asyncio
async def test_only_eligible_queries_use_quota(monkeypatch, settings):
    api = AsyncMock(return_value=[])
    monkeypatch.setattr(tp_recent, "fetch", api)
    for q in (replace(TRIP, adults=2), replace(TRIP, currency="USD"), replace(TRIP, depart=date.today())):
        assert await tp_collect.collect_background(settings, q) is None
    assert await tp_collect.collect_background(settings, TRIP) == 0
    api.assert_awaited_once_with(TRIP, settings.tp_token)
    assert not settings.forecast_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_preview", [True, False])
async def test_rate_limit_shared_without_retry_or_sensitive_logs(monkeypatch, settings, caplog, first_preview):
    api = AsyncMock(side_effect=httpx.HTTPStatusError(
        settings.tp_token, request=httpx.Request("GET", "https://example.org/MOW"),
        response=httpx.Response(429, headers={"Retry-After": "1200"}),
    ))
    monkeypatch.setattr(tp_recent, "fetch", api)
    target = SimpleNamespace(show_preview=AsyncMock(return_value=True))
    start = time.monotonic()
    if first_preview:
        assert await preview(settings, target) is None
        assert await tp_collect.collect_background(settings, TRIP) is None
    else:
        assert await tp_collect.collect_background(settings, TRIP) is None
        assert await preview(settings, target) is None
    assert tp_collect._resume_at >= start + 1200
    api.assert_awaited_once_with(TRIP, settings.tp_token)
    assert settings.tp_token not in caplog.text and TRIP.origin not in caplog.text
    target.show_preview.assert_not_awaited()
    assert not settings.forecast_dir.exists()


def test_retry_delay_handles_http_date_and_missing_header():
    until = datetime.now(timezone.utc) + timedelta(minutes=45)
    assert 2690 < tp_collect._retry_delay(format_datetime(until)) <= 2700
    assert tp_collect._retry_delay("") == 900
    assert tp_collect._retry_delay("invalid") == 900


@pytest.mark.asyncio
async def test_timeout_and_cancellation(monkeypatch, settings):
    async def hang(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(tp_recent, "fetch", hang)
    monkeypatch.setattr(tp_collect, "BACKGROUND_TIMEOUT", 0.01)
    assert await asyncio.wait_for(tp_collect.collect_background(settings, TRIP), 1) is None
    monkeypatch.setattr(tp_recent, "fetch", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await tp_collect.collect_background(settings, TRIP)
    assert not settings.forecast_dir.exists()


@pytest.mark.asyncio
async def test_archive_failure_does_not_hold_or_hide_preview(monkeypatch, settings, caplog):
    release = asyncio.Event()

    async def delayed_write(*args):
        await release.wait()
        raise OSError(settings.tp_token)

    monkeypatch.setattr(tp_recent, "fetch", AsyncMock(return_value=[observation(10)]))
    monkeypatch.setattr(tp_collect.asyncio, "to_thread", delayed_write)
    target = SimpleNamespace(show_preview=AsyncMock(return_value=True))
    try:
        result = await asyncio.wait_for(preview(settings, target), 1)
        assert result.min_price == 3500
        assert tp_collect._writes
    finally:
        release.set()
        await finish_writes()
    assert await tp_collect.collect_background(settings, TRIP) is None
    assert "archive_error=OSError" in caplog.text and settings.tp_token not in caplog.text
