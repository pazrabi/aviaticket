"""Проверки общего пула. Сеть и рабочая БД не используются."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date

import pytest

from avia import chrome_worker, droidhub, pipeline
from avia.admin_panel import build_phone_order
from avia.chrome_city import same_search
from avia.collector import Snapshot
from avia.config import (
    ChromeWorker,
    Settings,
    load_settings,
    load_sites,
    parse_chrome_workers,
)
from avia.fresh_cache import FreshCache
from avia.guard import SearchGuard
from avia.health import check_health_alerts
from avia.metrics import MetricsStore, wait_metrics_io
from avia.models import Query
from avia.parsers.city_travel import parse_city_travel, results_complete
from avia.samples import save_sample
from avia.sites import build_url
from avia.speed import get_speed_table, reset_speed_tables

CITY = next(s for s in load_sites() if s.name == "city_travel")
Q = Query("MOW", "LED", date(2027, 1, 26))
URL = build_url(CITY, Q)
WORKERS = (
    ChromeWorker("moscow", "local", ("city_travel",)),
    ChromeWorker("bulgaria", "avia-bg", ("city_travel",)),
    ChromeWorker("nj", "avia-nj", ("city_travel",)),
)
CARD = """S7 Airlines
S7-1015
16:10
26 янв
Москва
DME
1 ч 45 мин
прямой
LED
17:55
26 янв
Санкт-Петербург
3 680 ₽
1 пассажир
Купить"""
TEXT = f"Поиск авиабилетов\nRU\nRUB\nВсе 1 вариант\n{CARD}\nПОЛЬЗОВАТЕЛЯМ\n{CARD}"
MOBILE = "S7 Airlines\n16:10\n26 янв\nDME\n1 ч 45 мин\nпрямой\nLED\n17:55\n26 янв\n1 пассажир\n3 680 ₽"


def desktop(text=TEXT):
    return Snapshot(URL, text, desktop=True)


@pytest.fixture()
def settings(tmp_path):
    droidhub._reset_pool()
    reset_speed_tables()
    cfg = Settings(
        sites=[replace(CITY, phone="redmi", phone_extend=False)],
        storage_dir=tmp_path, debug_dir=tmp_path / "debug", chrome_workers=WORKERS,
        droidhub_url="https://hub.invalid", droidhub_token="fake",
        price_timeline=False, fast_stop=False, site_fuse_enabled=False,
    )
    yield cfg
    assert wait_metrics_io()
    droidhub._reset_pool()
    reset_speed_tables()


def test_explicit_workers(monkeypatch):
    assert load_settings().chrome_workers == ()
    raw = json.dumps({w.name: {"target": w.target, "sites": w.sites} for w in WORKERS})
    monkeypatch.setenv("CHROME_WORKERS", raw)
    assert load_settings().chrome_workers == WORKERS


@pytest.mark.parametrize("value", [
    "invalid", "[]", '{"a":{}}',
    '{"a":{"target":"-oBad","sites":["city_travel"]}}',
    '{"a":{"target":"ssh host","sites":["city_travel"]}}',
    '{"a":{"target":"local","sites":[]}}',
    '{"a":{"target":"local","sites":["aviasales_cache"]}}',
    '{"a":{"target":"local","sites":["*"]}}',
    '{"a":{"target":"local","sites":["city_travel"]},"b":{"target":"local","sites":["city_travel"]}}',
])
def test_bad_workers_rejected(value):
    with pytest.raises(ValueError):
        parse_chrome_workers(value, load_sites())


def test_desktop_city():
    snap = desktop()
    assert results_complete(snap)
    offers = parse_city_travel(snap, Q)
    assert len(offers) == offers.total == 1
    assert offers.skipped == 0
    assert offers[0].price == 3680 and offers[0].currency == "RUB"
    assert offers[0].depart_at == "2027-01-26T16:10"
    assert offers[0].arrive_at == "2027-01-26T17:55"
    assert offers[0].flight_numbers == ["S71015"]
    assert offers[0].transfers == 0
    assert offers[0].duration == "1ч 45м"
    assert offers[0].url == URL
    assert not results_complete(desktop(TEXT.replace("Все 1", "Все 20")))
    assert not results_complete(desktop(TEXT.replace("Все 1 вариант", "")))
    assert not results_complete(replace(snap, blocked=True))
    assert not parse_city_travel(replace(snap, blocked=True), Q)


@pytest.mark.parametrize(("a", "b"), [
    ("RUB", "USD"), ("3 680 ₽", "3 680 $"), ("3 680 ₽", "0 ₽"), ("3 680 ₽", "3 68 ₽"),
    ("26 янв", "27 янв"), ("DME", "SVX"), ("LED", "AER"), ("16:10", "26:33"),
    ("17:55", "17:88"), ("прямой", "1 пересадка"), ("1 пассажир", "2 пассажира"),
    ("S7-1015", "Лучшая цена"), ("1 ч 45 мин", "неизвестно"),
])
def test_desktop_does_not_invent_offers(a, b):
    assert not parse_city_travel(desktop(TEXT.replace(a, b)), Q)


def test_desktop_whole_hour_flight_from_moscow_to_samara():
    q = Query("MOW", "KUF", date(2027, 2, 16))
    text = ("RU\nRUB\nВсе 1 вариант\nРоссия\nSU-6391\n13:50\n16 фев\nМосква\nSVO\n"
            "2 часа\nпрямой\nKUF\n16:50\n16 фев\nСамара\n6 442 ₽\n1 пассажир\nКупить")
    snap = Snapshot(build_url(CITY, q), text, desktop=True)
    fares = parse_city_travel(snap, q)
    assert results_complete(snap) and fares.total == len(fares) == 1 and fares.skipped == 0
    assert fares[0].duration == "2ч 00м" and fares[0].price == 6442 and fares[0].flight_numbers == ["SU6391"]


@pytest.mark.parametrize(("duration", "expected"), [
    ("1 час", "1ч 00м"), ("5 часов", "5ч 00м"), ("1 час 05 минут", "1ч 05м"),
    ("1 минута", "0ч 01м"), ("24 минуты", "0ч 24м"), ("45 мин", "0ч 45м"),
    ("2 ч 60 мин", None), ("0 часов", None), ("2 часа в пути?", None), ("2 часовых", None),
])
def test_desktop_duration_variants(duration, expected):
    results = parse_city_travel(desktop(TEXT.replace("1 ч 45 мин", duration)), Q)
    if expected is None:
        assert not results
    else:
        assert results[0].duration == expected


def test_same_search_checks_everything_except_generated_id():
    end = "facade00" * 4
    actual = URL[:-32] + end
    assert same_search(actual, URL)
    assert not same_search(actual.replace("MOW", "LED"), URL)
    assert not same_search(actual.replace("city.travel", "city.travel.invalid"), URL)
    assert not same_search(actual.replace("2027", "2028"), URL)
    assert not same_search(actual.replace("1-0-0", "2-0-0"), URL)
    assert not same_search(actual + "/bad", URL)


def test_year_rollover_and_duplicates():
    card = CARD.replace("16:10\n26 янв", "23:10\n31 дек").replace("17:55\n26 янв", "00:55\n1 янв")
    snap = desktop("RUB\nВсе 2 варианта\n" + card + "\n" + card.replace("3 680", "1 955"))
    offers = parse_city_travel(snap, replace(Q, depart=date(2026, 12, 31)))
    assert len(offers) == 1 and offers[0].price == 1955
    assert offers[0].arrive_at == "2027-01-01T00:55"


BACK = """Pobeda
DP-6826
20:45
30 янв
Санкт-Петербург
LED
1 ч 30 мин
прямой
SVO
22:15
30 янв
Москва"""
RT = TEXT.replace("3 680 ₽", BACK + "\n8 514 ₽\nТуда и обратно")


def test_round_trip_requires_both_routes_dates_and_combined_price():
    q = replace(Q, return_date=date(2027, 1, 30))
    result, = parse_city_travel(desktop(RT), q)
    assert result.price == 8514 and result.back.flight_numbers == ["DP6826"]
    assert result.back.depart_at == "2027-01-30T20:45"
    assert result.depart_at == "2027-01-26T16:10"
    assert not parse_city_travel(desktop(RT), Q)
    assert not parse_city_travel(desktop(TEXT), q)
    for wrong in (RT.replace("30 янв", "1 фев"), RT.replace("SVO", "AER"),
                  RT.replace("DME", "SVX"), RT.replace("26 янв", "24 янв")):
        assert not parse_city_travel(desktop(wrong), q)


def test_desktop_connection_requires_both_flights():
    text = TEXT.replace("S7-1015", "S7-1015\nS7-2021").replace("прямой", "1 пересадка")
    text = text.replace("3 680 ₽", "Казань, 6 часов\n3 680 ₽")
    result, = parse_city_travel(desktop(text), Q)
    assert result.transfers == 1
    assert result.flight_numbers == ["S71015", "S72021"]
    assert result.layovers == ["Казань, 6 часов"]
    assert not parse_city_travel(desktop(text.replace("S7-2021\n", "")), Q)
    short = desktop(text.replace("6 часов", "3ч 15м").replace("Все 1 вариант", "Все варианты (1)"))
    assert results_complete(short) and parse_city_travel(short, Q)[0].layovers == ["Казань, 3ч 15м"]
    mixed = desktop(text.replace("S7 Airlines\nS7-1015\nS7-2021", "Pobeda\nUral Airlines"))
    leg, = parse_city_travel(mixed, Q)
    assert leg.airline == "Pobeda, Ural Airlines" and leg.flight_numbers is None


@pytest.mark.asyncio
async def test_busy_phone_immediately_uses_idle_servers(settings, monkeypatch):
    assert droidhub.try_acquire_free(["redmi"]) == "redmi"
    seen = []
    barrier = asyncio.Event()

    async def collect(worker, site, q, extra):
        seen.append(worker.name)
        if len(seen) == 3:
            barrier.set()
        await barrier.wait()
        return desktop()

    monkeypatch.setattr(chrome_worker, "collect", collect)
    jobs = [pipeline._run_site(settings.sites[0], Q, settings, guard=SearchGuard()) for _ in range(3)]
    results = await asyncio.wait_for(asyncio.gather(*jobs), 3)
    assert all(r.ok and r.offers[0].price == 3680 and not r.partial for r in results)
    assert {r.device for r in results} == {w.device for w in WORKERS}
    assert sorted(seen) == ["bulgaria", "moscow", "nj"]
    assert droidhub._busy_devices == {"redmi"}
    await droidhub.release("redmi")


@pytest.mark.asyncio
async def test_phone_keeps_unknown_site_and_unsupported_queries(settings, monkeypatch):
    seen = []

    async def phone(_cfg, dev, url, **kwargs):
        seen.append(dev)
        return Snapshot(url, MOBILE), True

    monkeypatch.setattr(droidhub, "_fetch_device_snapshot", phone)
    for q in (Q, replace(Q, adults=2)):
        result = await pipeline._run_site(settings.sites[0], q, settings, guard=SearchGuard())
        assert result.ok and result.device == "redmi"
    assert seen == ["redmi", "redmi"]
    assert not droidhub._busy_devices


@pytest.mark.asyncio
async def test_no_phone_no_unlisted_server(settings, monkeypatch):
    settings.droidhub_token = ""
    monkeypatch.setattr(pipeline, "fetch_snapshot", lambda *a, **k: pytest.fail("legacy browser"))
    monkeypatch.setattr(chrome_worker, "collect", lambda *a, **k: pytest.fail("worker"))
    for site, query in [
        (CITY, replace(Q, return_date=date(2027, 1, 21))),
        (CITY, replace(Q, adults=3)),
        (CITY, replace(Q, currency="USD")),
        (replace(CITY, name="unlisted"), Q),
    ]:
        result = await pipeline._run_site(site, query, settings, guard=SearchGuard())
        assert not result.ok and not result.offers


@pytest.mark.asyncio
async def test_singleflight_cache_and_metrics(settings, monkeypatch):
    settings.droidhub_token = ""
    settings.metrics = MetricsStore(settings.storage_dir / "metrics.sqlite")
    calls = []

    async def collect(worker, site, q, extra):
        calls.append(worker.name)
        await asyncio.sleep(0)
        return desktop()

    monkeypatch.setattr(chrome_worker, "collect", collect)
    guard = SearchGuard()
    results = await asyncio.gather(*(pipeline.search(Q, settings, guard=guard) for _ in range(5)))
    assert all(result[0].ok for result in results)
    assert sum(result[0].cached for result in results) == 4
    assert calls == ["moscow"]
    res = next(result[0] for result in results if not result[0].cached)
    assert res.device == "chrome:moscow"
    assert res.fetch_seconds is not None and res.queue_wait is not None
    settings.metrics.record_results("user", [res])
    assert wait_metrics_io()
    with settings.metrics._connect() as db:
        row = db.execute("SELECT site, device, outcome, offers FROM attempts").fetchone()
        assert tuple(row) == ("city_travel", "chrome:moscow", "ok", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("phone_blocked", [True, False])
async def test_captcha_pauses_whole_site_for_other_devices_and_background(settings, monkeypatch, phone_blocked):
    clock = [1000.0]
    guard = SearchGuard(clock=lambda: clock[0])
    calls = []

    async def collect(worker, site, q, extra):
        calls.append(worker.device)
        return replace(desktop(), blocked=True)

    async def phone(_cfg, dev, url, **kwargs):
        calls.append(dev)
        return Snapshot(url, "captcha", blocked=True), False

    monkeypatch.setattr(chrome_worker, "collect", collect)
    monkeypatch.setattr(droidhub, "_fetch_device_snapshot", phone)
    if not phone_blocked:
        settings.droidhub_token = ""
    first = await pipeline._run_site(settings.sites[0], Q, settings, guard=guard)
    assert first.captcha and not first.ok
    assert calls == (["redmi"] if phone_blocked else ["chrome:moscow"])
    settings.droidhub_token = "fake"
    for prio in (0, 1, 2):
        again = await pipeline._run_site(settings.sites[0], replace(Q, origin="KUF"),
                                         settings, priority=prio, guard=guard)
        assert not again.ok and not again.device
        clock[0] += 60
    assert len(calls) == 1
    assert guard.site_paused(CITY.name)
    clock[0] += 3600
    assert not guard.site_paused(CITY.name)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "wrong", "partial", "skipped", "failed", "cancelled"])
async def test_no_duplicate_after_dispatch_and_no_cache_of_bad_results(settings, monkeypatch, mode):
    settings.droidhub_token = ""
    cache = FreshCache()
    calls = []

    async def collect(worker, site, q, extra):
        calls.append(worker.device)
        if mode == "failed":
            raise chrome_worker.WorkerError("Сбой серверного браузера")
        if mode == "cancelled":
            raise asyncio.CancelledError
        text = {"empty": "", "wrong": TEXT.replace("26 янв", "25 янв"),
                "partial": TEXT.replace("Все 1", "Все 2"),
                "skipped": "RUB\nВсе 2 варианта\n" + CARD + "\n" + CARD.replace("DME", "KUF")}[mode]
        return desktop(text)

    monkeypatch.setattr(chrome_worker, "collect", collect)
    coro = pipeline.search(Q, settings, guard=SearchGuard(), fresh_cache=cache, fresh_max_age=300)
    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await coro
    else:
        result, = await coro
        if mode in ("partial", "skipped"):
            assert result.ok and result.partial and len(result.offers) == 1
        else:
            assert not result.ok and not result.offers
    assert calls == ["chrome:moscow"]
    assert not droidhub._busy_devices
    assert len(cache) == 0
    assert not settings.debug_dir.exists()


@pytest.mark.asyncio
async def test_no_connection_before_dispatch_next_free_worker(settings, monkeypatch):
    settings.droidhub_token = ""
    calls = []

    async def collect(worker, site, q, extra):
        calls.append(worker.name)
        if len(calls) == 1:
            raise chrome_worker.Unavailable
        return desktop()

    monkeypatch.setattr(chrome_worker, "collect", collect)
    result = await pipeline._run_site(CITY, Q, settings, guard=SearchGuard())
    assert result.ok and result.device == "chrome:bulgaria"
    assert calls == ["moscow", "bulgaria"]
    assert not droidhub._busy_devices


def seed(metrics, dev, seconds, *, complete=6, runs=6, site="city_travel", priority=2):
    for i in range(runs):
        metrics.record_run(
            source="bg" if priority else "user", site=site, ok=True, partial=i >= complete,
            captcha=False, error=None, offers=12, elapsed=seconds, device=dev,
            fetch_seconds=seconds, priority=priority,
        )


@pytest.mark.asyncio
async def test_fast_complete_server_can_win_with_a_free_phone(settings, monkeypatch):
    metrics = MetricsStore(settings.storage_dir / "metrics.sqlite")
    seed(metrics, "redmi", 20, priority=0)
    seed(metrics, "chrome:moscow", 1, complete=1)
    seed(metrics, "chrome:bulgaria", 7)
    seed(metrics, "chrome:nj", 2, runs=1)
    seed(metrics, "chrome:nj", 1, site="other")
    seed(metrics, "redmi", 4, site="other")
    table = get_speed_table(settings)
    assert table.mixed_order("other", ["redmi"], ["chrome:nj"], 0)[0] == "chrome:nj"
    assert table.mixed_order("city_travel", ["redmi"], [w.device for w in WORKERS], 2)[0] == "chrome:nj"

    async def collect(worker, site, q, extra):
        assert worker.name == "bulgaria"
        return desktop()

    monkeypatch.setattr(chrome_worker, "collect", collect)
    result = await pipeline._run_site(settings.sites[0], Q, settings, guard=SearchGuard())
    assert result.ok and result.device == "chrome:bulgaria"
    assert not droidhub._busy_devices


@pytest.mark.asyncio
async def test_two_background_slots_do_not_wait_for_the_same_phone(settings, monkeypatch):
    mobile = settings.sites[0]
    settings.sites = [replace(mobile, name="first"), replace(mobile, name="other"), mobile]
    settings.search_parallel_bg = 2
    settings.speed_routing = False
    started = asyncio.Event()
    server_done = asyncio.Event()

    async def phone(_cfg, dev, url, **kwargs):
        started.set()
        await server_done.wait()
        return Snapshot(url, MOBILE), True

    async def collect(worker, site, q, extra):
        assert started.is_set()
        server_done.set()
        return desktop()

    monkeypatch.setattr(chrome_worker, "collect", collect)
    monkeypatch.setattr(droidhub, "_fetch_device_snapshot", phone)
    results = await asyncio.wait_for(pipeline.search(Q, settings, priority=2, guard=SearchGuard()), 3)
    assert [r.site for r in results] == ["first", "other", CITY.name]
    assert [r.device for r in results] == ["redmi", "redmi", "chrome:moscow"]
    assert all(r.ok for r in results)


def test_site_block_survives_restart_and_removal_of_machine(settings):
    m = MetricsStore(settings.storage_dir / "metrics.sqlite")
    m.record_run("bg", CITY.name, False, False, True, "капча", 0, 3, device="retired", priority=2)
    reset_speed_tables()
    table = get_speed_table(settings)
    for priority in (0, 1, 2):
        assert table.mixed_order(CITY.name, ["redmi"], ["chrome:moscow"], priority) == []
        assert table.mixed_order("other", ["redmi"], ["chrome:moscow"], priority)


def test_health_and_admin_show_servers_not_phones(settings):
    m = MetricsStore(settings.storage_dir / "metrics.sqlite")
    seed(m, "chrome:bulgaria", 7, complete=4)
    status = build_phone_order({"settings": settings})
    assert "Серверы Chromium" in status and "bulgaria" in status and "фон 4/6" in status
    for _ in range(3):
        m.record_run("bg", CITY.name, False, False, False, "нет сети", 0, 3, device="chrome:nj")
    alerts = check_health_alerts(m)
    assert len(alerts) == 1 and "на сервере" in alerts[0] and "chrome:nj" in alerts[0]
    assert "на телефоне" not in alerts[0]
    assert save_sample(CITY.name, desktop(), Q, settings.storage_dir / "samples") is None
    assert not (settings.storage_dir / "samples").exists()


def test_exponential_quarantine_backoff_breaks_12m_bg_death_loop(settings):
    """Повторные провалы проб увеличивают карантин (10м → 30м → 1ч → 3ч → 6ч),
    чтобы фон раз в 12 минут не застревал вечно на сломанном сервере."""
    m = MetricsStore(settings.storage_dir / "metrics.sqlite")
    t0 = 1_700_000_000.0
    for i in range(6):
        m.record_run(
            "bg", "tutu", True, False, False, None, 20, 12.0,
            device="redmi", fetch_seconds=12.0, priority=2, ts=t0 + i * 10,
        )
    # 3 провала на Болгарии → карантин 600 с (10 мин)
    for i in range(3):
        m.record_run(
            "bg", "tutu", False, False, False, "err", 0, 20.0,
            device="chrome:bulgaria", fetch_seconds=20.0, priority=2, ts=t0 + 100 + i * 10,
        )
    table = get_speed_table(settings)
    st3 = table.get_pair_status("tutu", "chrome:bulgaria", now=t0 + 125)
    assert st3.in_quarantine and st3.quarantine_seconds == 600.0

    # Через 12 мин (720 с > 600 с) карантин истёк → awaiting_trial:
    # люди (0) и подписки (1) не трогают пробу, её забирает только фон (2).
    t_trial1 = t0 + 120 + 720
    table.invalidate()
    assert table.mixed_order("tutu", ["redmi"], ["chrome:bulgaria"], priority=0, now=t_trial1) == ["redmi"]
    assert table.mixed_order("tutu", ["redmi"], ["chrome:bulgaria"], priority=1, now=t_trial1) == ["redmi"]
    assert table.mixed_order("tutu", ["redmi"], ["chrome:bulgaria"], priority=2, now=t_trial1)[0] == "chrome:bulgaria"

    # Проба №1 провалилась (4-й провал подряд) → карантин 1800 с (30 мин).
    # Ещё через 12 мин Болгария ВСЁ ЕЩЁ в карантине, фон уходит на здоровый redmi!
    m.record_run(
        "bg", "tutu", False, False, False, "err", 0, 20.0,
        device="chrome:bulgaria", fetch_seconds=20.0, priority=2, ts=t_trial1,
    )
    table.invalidate()
    st4 = table.get_pair_status("tutu", "chrome:bulgaria", now=t_trial1 + 720)
    assert st4.in_quarantine and st4.quarantine_seconds == 1800.0
    assert table.mixed_order("tutu", ["redmi"], ["chrome:bulgaria"], priority=2, now=t_trial1 + 720) == ["redmi"]

    # Дальнейшие провалы проб: 5 → 1ч, 6 → 3ч, 7 → 6ч (потолок).
    expected = [(5, 3600.0), (6, 10800.0), (7, 21600.0), (8, 21600.0)]
    ts = t_trial1
    for count, secs in expected:
        ts += 100
        m.record_run(
            "bg", "tutu", False, False, False, "err", 0, 20.0,
            device="chrome:bulgaria", fetch_seconds=20.0, priority=2, ts=ts,
        )
        table.invalidate()
        st = table.get_pair_status("tutu", "chrome:bulgaria", now=ts + 10)
        assert st.consecutive_failures == count
        assert st.in_quarantine and st.quarantine_seconds == secs


@pytest.mark.asyncio
async def test_busy_healthy_phone_waits_instead_of_jumping_to_proven_unreliable_server(settings, monkeypatch):
    """Если здоровый телефон ненадолго занят, запрос ждёт его (patience > 0),
    а не прыгает мгновенно на доказанно ненадёжный сервер."""
    m = MetricsStore(settings.storage_dir / "metrics.sqlite")
    seed(m, "redmi", 10, complete=6, runs=6)
    # 5 провалов + 1 успех: сервер не в карантине, но доказанно ненадёжен (p_lower < 0.6)
    for i in range(5):
        m.record_run(
            "bg", CITY.name, False, False, False, "err", 0, 20.0,
            device="chrome:bulgaria", fetch_seconds=20.0, priority=2,
        )
    m.record_run(
        "bg", CITY.name, True, False, False, None, 10, 20.0,
        device="chrome:bulgaria", fetch_seconds=20.0, priority=2,
    )
    settings.chrome_workers = (ChromeWorker("bulgaria", "avia-bg", (CITY.name,)),)
    order = get_speed_table(settings).mixed_order(CITY.name, ["redmi"], ["chrome:bulgaria"], priority=0)
    assert list(order) == ["redmi", "chrome:bulgaria"]
    assert order.preferred_count == 1 and order.patience > 0

    assert droidhub.try_acquire_free(["redmi"]) == "redmi"

    async def release_soon():
        await asyncio.sleep(0.05)
        await droidhub.release("redmi")

    async def phone(_cfg, dev, url, **kwargs):
        return Snapshot(url, MOBILE), True

    monkeypatch.setattr(droidhub, "_fetch_device_snapshot", phone)
    monkeypatch.setattr(chrome_worker, "collect", lambda *a, **k: pytest.fail("should wait for healthy phone"))
    releaser = asyncio.create_task(release_soon())
    result = await asyncio.wait_for(pipeline._run_site(settings.sites[0], Q, settings, guard=SearchGuard()), 3)
    await releaser
    assert result.ok and result.device == "redmi"
    assert not droidhub._busy_devices
