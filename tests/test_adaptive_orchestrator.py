"""Тесты самоадаптивного оркестратора под переменный состав телефонов и серверов."""
from __future__ import annotations

import asyncio
from datetime import date
import time

import pytest

from avia import chrome_worker, pipeline
from avia.collector import Snapshot
from avia.config import ChromeWorker, Settings, SiteConfig, load_sites
from avia.dispatcher import plan_live_assignment
from avia.droidhub import DroidhubError, PreferenceList, fetch_page_snapshot_any
from avia.fresh_cache import FreshCache
from avia.guard import SearchGuard
from avia.models import Offer, Query, SiteResult
from avia.speed import PairStatus, SpeedStats, SpeedTable


def test_sites_yaml_uses_auto_phones_without_dead_hardcode():
    """Все телефонные сайты в config/sites.yaml используют phone='auto', без хардкода мёртвых устройств."""
    sites = load_sites()
    phone_sites = [s for s in sites if s.enabled and s.source == "browser" and s.phone]
    assert len(phone_sites) >= 6
    for s in phone_sites:
        assert s.phone == "auto", f"{s.name} has hardcoded phone={s.phone!r}"


def test_dynamic_chrome_worker_job_timeout():
    """Серверный таймаут адаптируется под settle_ms сайта (минимум 55с, для тяжёлых сайтов больше)."""
    fast_site = SiteConfig(name="city_travel", url_template="https://city.travel", settle_ms=15000)
    heavy_site = SiteConfig(name="aviakassa", url_template="https://www.aviakassa.com", settle_ms=52000)
    assert chrome_worker.job_timeout(fast_site) == chrome_worker.JOB_TIMEOUT == 55
    assert chrome_worker.job_timeout(heavy_site) == 70


@pytest.mark.asyncio
async def test_api_site_bypasses_browser_semaphore(monkeypatch):
    """API-источник стартует мгновенно, даже если все слоты браузерного семафора заняты."""
    slow_browser = SiteConfig(name="slow_browser", source="browser", url_template="https://slow.test")
    fast_api = SiteConfig(name="fast_api", source="api", parser="travelpayouts", url_template="")
    settings = Settings(sites=[slow_browser, fast_api], search_parallel_live=1, live_assignment=False, hedge=False)

    browser_started = asyncio.Event()
    api_finished = asyncio.Event()
    order: list[str] = []

    async def fake_run_site(site, q, s, **kwargs):
        if site.source == "browser":
            browser_started.set()
            # Ждём, пока API завершится — если бы API ждал семафор (limit=1), это был бы дедлок
            await asyncio.wait_for(api_finished.wait(), timeout=2.0)
            order.append("browser")
            return SiteResult(site=site.name, ok=True, offers=[Offer(site=site.name, price=5000)])
        await asyncio.wait_for(browser_started.wait(), timeout=2.0)
        order.append("api")
        api_finished.set()
        return SiteResult(site=site.name, ok=True, offers=[Offer(site=site.name, price=4500)])

    monkeypatch.setattr(pipeline, "_run_site", fake_run_site)
    q = Query("MOW", "IST", date(2027, 1, 25))
    res = await pipeline.search(q, settings, priority=0, guard=SearchGuard())
    assert len(res) == 2 and all(r.ok for r in res)
    assert order == ["api", "browser"]


@pytest.mark.asyncio
async def test_deep_reuses_complete_cache_but_refetches_partial(monkeypatch):
    """В углублённом поиске (deep=True, fresh_max_age>0) полные (not partial) результаты берутся из FreshCache,
    а partial-результаты пересобираются на полную глубину.
    """
    s_complete = SiteConfig(name="complete_site", url_template="https://a.test")
    s_partial = SiteConfig(name="partial_site", url_template="https://b.test")
    settings = Settings(sites=[s_complete, s_partial], live_assignment=False, hedge=False)
    q = Query("MOW", "IST", date(2027, 1, 25))

    cache = FreshCache()
    cache.put(q, "complete_site", SiteResult("complete_site", True, [Offer("complete_site", 8000)], partial=False))
    cache.put(q, "partial_site", SiteResult("partial_site", True, [Offer("partial_site", 9000)], partial=True))

    called: list[str] = []

    async def fake_run_site(site, q_arg, s, **kwargs):
        called.append(site.name)
        return SiteResult(site=site.name, ok=True, offers=[Offer(site=site.name, price=7500)], partial=False)

    monkeypatch.setattr(pipeline, "_run_site", fake_run_site)
    res = await pipeline.search(
        q, settings, priority=0, deep=True, guard=SearchGuard(), fresh_cache=cache, fresh_max_age=300.0
    )
    by_name = {r.site: r for r in res}
    assert called == ["partial_site"]
    assert by_name["complete_site"].offers[0].price == 8000
    assert by_name["partial_site"].offers[0].price == 7500 and not by_name["partial_site"].partial


def test_plan_live_assignment_does_not_steal_phone_for_healthy_server_site():
    """Сайт со здоровым серверным Chromium не отбирает телефон у чисто-телефонных сайтов."""
    s_phone1 = SiteConfig(name="kupibilet", url_template="https://k.test", phone="auto")
    s_phone2 = SiteConfig(name="tutu", url_template="https://t.test", phone="auto")
    s_server = SiteConfig(name="city_travel", url_template="https://c.test", phone="auto")
    worker = ChromeWorker("nj", "unix:nj", ("city_travel",))
    settings = Settings(sites=[s_phone1, s_phone2, s_server], chrome_workers=(worker,))

    class StubSpeed:
        def get_stats(self, site, dev, cls, now=None):
            return SpeedStats(site=site, phone=dev, class_name=cls, n=10, p_lower=0.9, cost=15.0)

        def get_pair_status(self, site, dev, now=None):
            return PairStatus(in_quarantine=False, awaiting_trial=False)

    assigned = plan_live_assignment(
        settings,
        [s_phone1, s_phone2, s_server],
        speed_table=StubSpeed(),
        screen_state={"p1": True, "p2": True},
        candidates_fn=lambda s, site, priority=0: ["p1", "p2"],
    )
    assert "city_travel" not in assigned
    assert set(assigned.keys()) == {"kupibilet", "tutu"}
    assert assigned["kupibilet"][0] != assigned["tutu"][0]


def test_mixed_order_pushes_awaiting_trial_last_for_live_users(tmp_path):
    """После карантина узел с awaiting_trial идёт в конец для живых пользователей (priority=0),
    но первым для фоновой проверки (priority=2).
    """
    settings = Settings(sites=[], storage_dir=tmp_path)
    tbl = SpeedTable(metrics_path=tmp_path / "metrics.sqlite", settings=settings)
    tbl._last_refresh = time.monotonic()
    tbl._stats[("city_travel", "chrome:nj", "live")] = SpeedStats(
        site="city_travel", phone="chrome:nj", class_name="live", n=10, ok_count=10, complete_count=10, p_lower=0.9, cost=16.0
    )
    tbl._stats[("city_travel", "chrome:moscow", "live")] = SpeedStats(
        site="city_travel", phone="chrome:moscow", class_name="live", n=10, ok_count=9, complete_count=9, p_lower=0.8, cost=10.0
    )
    tbl._pairs[("city_travel", "chrome:nj")] = PairStatus(in_quarantine=False, awaiting_trial=False)
    tbl._pairs[("city_travel", "chrome:moscow")] = PairStatus(in_quarantine=False, awaiting_trial=True)

    live_order = tbl.mixed_order("city_travel", [], ["chrome:moscow", "chrome:nj"], priority=0)
    bg_order = tbl.mixed_order("city_travel", [], ["chrome:moscow", "chrome:nj"], priority=2)
    assert live_order == ["chrome:nj"]
    assert bg_order[0] == "chrome:moscow"


def test_price_timeline_downsamples_to_at_most_12_points(monkeypatch):
    """Большое число чанков прореживается равномерно до <= 12 точек (сохраняя первую и последнюю)."""
    from avia import price_timeline
    from avia.parsers import PARSERS

    calls = 0

    def fake_parser(snap, q):
        nonlocal calls
        calls += 1
        return [Offer(site="fake", price=10000 - len(snap.json_payloads) * 10)]

    monkeypatch.setitem(PARSERS, "fake_tl", fake_parser)
    big_body = "{" + (" " * 10_000) + "}"
    snap = Snapshot(
        url="https://fake.test",
        text="",
        json_payloads=[(f"https://fake.test/{i}", big_body) for i in range(35)],
        payload_times=[float(i + 1) for i in range(35)],
    )
    site = SiteConfig(name="fake", parser="fake_tl", url_template="https://fake.test")
    res = price_timeline._compute_timeline(site, snap, Query("MOW", "LED", date(2027, 1, 25)), Settings(sites=[site]))
    assert res is not None
    assert calls == 12
    assert len(res["points"]) == 12
    assert res["points"][0]["t"] == 1.0
    assert res["points"][-1]["t"] == 35.0


@pytest.mark.asyncio
async def test_fetch_page_snapshot_any_respects_retry_deadline(monkeypatch):
    """При истечении retry_deadline живой поиск не начинает новый повтор на следующем телефоне."""
    from avia import droidhub

    tried_devs: list[str] = []

    async def fake_fetch(settings, dev, url, **kwargs):
        tried_devs.append(dev)
        raise DroidhubError("таймаут при обращении к droidhub", status_code=504)

    monkeypatch.setattr(droidhub, "_fetch_device_snapshot", fake_fetch)
    droidhub._reset_pool()

    settings = Settings(sites=[], droidhub_url="http://127.0.0.1:1", droidhub_token="t")
    with pytest.raises(DroidhubError):
        await fetch_page_snapshot_any(
            settings,
            ["phone1", "phone2", "phone3"],
            "https://example.com",
            priority=0,
            retry_deadline=time.monotonic() - 1.0,  # бюджет уже истёк
        )
    assert tried_devs == ["phone1"]


def test_ttravel_results_pending_detects_spinner():
    from avia.parsers.ttravel import parse_ttravel

    snap_loading = Snapshot(url="https://t-travel.ru/", text="Москва – Стамбул Ищем лучшие предложения")
    assert parse_ttravel.results_pending(snap_loading) is True
    assert parse_ttravel.results_pending(Snapshot(url="https://t-travel.ru/", text="Билеты не найдены")) is False


@pytest.mark.asyncio
async def test_hedge_disabled_when_tight_fleet(monkeypatch):
    """При нехватке телефонов (tight_fleet=True) хедж не запускается, чтобы не отнимать телефон у других сайтов."""
    site = SiteConfig(name="ttravel", url_template="https://t.test", phone="auto")
    settings = Settings(sites=[site], hedge=True, live_assignment=False)

    hedge_called = []
    monkeypatch.setattr("avia.hedge.hedge_risky", lambda *a, **kw: hedge_called.append(1) or True)
    monkeypatch.setattr(pipeline, "phone_enabled", lambda s, sc: True)
    monkeypatch.setattr(pipeline, "candidates", lambda s, sc, priority=0: ["p1", "p2"])

    async def fake_from_browser(*args, **kwargs):
        return [Offer(site="ttravel", price=5000)], "https://t.test", False

    monkeypatch.setattr(pipeline, "_from_browser", fake_from_browser)
    res = await pipeline._run_site(
        site, Query("MOW", "LED", date(2027, 1, 25)), settings, priority=0, guard=SearchGuard(), tight_fleet=True
    )
    assert res.ok and hedge_called == []

