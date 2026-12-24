"""Проверки выдачи Туту на сервере. Телефонные примеры не меняются."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from playwright.async_api import Browser

from avia import chrome_worker, pipeline
from avia.chrome_tutu import read_tutu, rubles
from avia.chrome_worker import _collect, supported
from avia.collector import Snapshot, UpstreamUnreachableError
from avia.config import ChromeWorker, Settings, load_sites
from avia.guard import SearchGuard
from avia.models import Query
from avia.parsers.tutu import parse_tutu, results_complete
from avia.pipeline import _process_snapshot
from avia.sites import build_url

SITE = next(s for s in load_sites() if s.name == "tutu")
QUERY = Query("KUF", "EVN", date(2026, 12, 8), return_date=date(2026, 12, 13))
CITIES = {"origin_id": "74", "origin_seo": "Samara", "destination_id": "236", "destination_seo": "Erevan"}
URL = build_url(SITE, QUERY, CITIES)
API = "https://offers-api.tutu.ru/avia/offers/v2"
FIXTURE = Path(__file__).parent / "fixtures/tutu/offers_rt_cheapest_kuf_evn.json"


def pages():
    # Исходный пример содержит только 8 предложений. Для полного сценария
    # разбиваем их на две последовательные страницы с одной сводкой.
    data = json.loads(FIXTURE.read_bytes())
    chunk = data[0] if isinstance(data, list) else data
    items = list(chunk["offers"]["actual"].items())
    assert len(items) == 8
    for offer in chunk["offers"]["actual"].values():
        for variant in offer["offerVariants"]:
            price = variant["price"]["value"]
            if price["amount"] == 3348100:
                price["amount"] = 3348148
    summary = chunk["summary"]
    summary["offersTotalAmount"] = summary["offersCurrentAmount"] = 8
    for key in ("currentMinPrice", "totalMinPrice"):
        summary[key]["amount"] = 3348200
    result = []
    for offset in (0, 4):
        part = deepcopy(chunk)
        part["pagination"] = {"offset": offset, "limit": 4}
        part["offers"]["actual"] = dict(items[offset:offset+4])
        result.append(part)
    return result


def snapshot(*chunks):
    return Snapshot(URL, "", [(API, json.dumps([c])) for c in chunks], desktop=True)


def test_tutu_worker_requires_one_adult():
    assert supported(SITE, QUERY)
    assert not supported(SITE, replace(QUERY, adults=2))


@pytest.mark.asyncio
@pytest.mark.parametrize("name,target", [("bulgaria", "unix:bulgaria"), ("nj", "avia-nj")])
async def test_worker_and_queue_agree_on_tutu(monkeypatch, tmp_path, name, target):
    wrapper = (Path(__file__).resolve().parents[1] / "deploy/avia-chrome-worker").read_text()
    line, = [s for s in wrapper.splitlines() if s.startswith("export AVIA_WORKER_SITES=")]
    allowed = set(line.partition("=")[2].split(","))
    assert allowed == {"city_travel", "ttravel", "tutu"}
    server = ChromeWorker(name, target, ("city_travel", "ttravel", "tutu"))
    settings = Settings(
        sites=[SITE], storage_dir=tmp_path, debug_dir=tmp_path / "debug",
        chrome_workers=(ChromeWorker("moscow", "local", ("city_travel",)), server),
        price_timeline=False, speed_routing=False, fast_stop=False,
    )
    requests = []

    async def transport(address, request, url):
        requests.append(address)
        assert chrome_worker._decode_request(request, [SITE], allowed) == (SITE, URL)
        assert url == URL
        return snapshot(*pages())

    monkeypatch.setattr(chrome_worker, "_remote", transport)
    monkeypatch.setattr(chrome_worker, "_via_socket", transport)
    result = await pipeline._run_site(SITE, QUERY, settings, guard=SearchGuard())
    assert requests == [server.socket_path or server.target]
    assert result.device == server.device and result.ok and not result.partial
    assert len(result.offers) == 8 and result.offers[0].price == 33482


@pytest.mark.parametrize("value, expected", [
    ({"amount": 854248, "fraction": 100, "currencyCode": "RUB"}, 8543),
    ({"amount": 404700, "fraction": 100, "currencyCode": "RUB"}, 4047),
    ({"amount": -50, "fraction": 100, "currencyCode": "RUB"}, None),
    ({"amount": True, "fraction": 100, "currencyCode": "RUB"}, None),
    ({"amount": 2, "fraction": 0, "currencyCode": "RUB"}, None),
    ({"amount": 2, "fraction": 1, "currencyCode": "EUR"}, None),
    ({"amount": 100, "fraction": 1}, None),
])
def test_display_price(value, expected):
    assert rubles(value) == expected


def test_desktop_unites_pages_and_matches_ticket():
    snap = snapshot(*pages())
    offers = parse_tutu(snap, QUERY)
    assert results_complete(snap)
    assert len(offers) == 8
    assert offers[0].price == 33482
    assert all(o.back and o.back.depart_at.startswith("2026-12-13") for o in offers)


def test_one_way_accepts_city_airports_and_checks_the_requested_iata():
    data = json.loads(FIXTURE.with_name("offers_first_mow_ala.json").read_bytes())
    chunk = data[0] if isinstance(data, list) else data
    chunk["sorting"]["selected"] = "cheapest"
    chunk["summary"]["offersCurrentAmount"] = chunk["summary"]["offersTotalAmount"] = 4
    for key in ("currentMinPrice", "totalMinPrice"):
        chunk["summary"][key]["amount"] = 1875400
    query = Query("MOW", "ALA", date(2026, 12, 12))
    cities = {"origin_id": "491", "origin_seo": "Moskva", "destination_id": "117", "destination_seo": "Almati"}
    snap = snapshot(chunk)
    snap.url = build_url(SITE, query, cities)
    offers = parse_tutu(snap, query)
    assert results_complete(snap)
    assert len(offers) == 4 and offers[0].price == 18754 and all(o.back is None for o in offers)
    assert not parse_tutu(snap, replace(query, destination="LED"))
    assert not parse_tutu(snap, replace(query, origin="KUF"))
    assert not parse_tutu(snap, replace(query, currency="USD"))


@pytest.mark.parametrize("mode", [
    "wrong_price", "recommended", "gap", "duplicate", "changed_total", "changed_price",
    "empty", "wrong_currency", "untrusted_origin", "missing_start", "blocked", "wrong_id",
    "mixed_legs", "missing_segment", "wrong_class", "malformed_date", "wrong_endpoint",
    "bad_quantity", "wrong_origin", "invalid_price",
])
def test_invalid_or_mixed_results(mode):
    a, b = pages()
    if mode == "wrong_price":
        for chunk in (a, b):
            for key in ("currentMinPrice", "totalMinPrice"):
                chunk["summary"][key]["amount"] = 100
    elif mode == "recommended":
        a["sorting"]["selected"] = "recommended"
    elif mode == "gap":
        b["pagination"]["offset"] = 3
    elif mode == "duplicate":
        b["offers"] = deepcopy(a["offers"])
    elif mode == "changed_total":
        b["summary"]["offersCurrentAmount"] = b["summary"]["offersTotalAmount"] = 10
    elif mode == "changed_price":
        b["summary"]["currentMinPrice"]["amount"] += 200
    elif mode == "empty":
        a["offers"]["actual"].clear()
    elif mode == "wrong_currency":
        next(iter(a["offers"]["actual"].values()))["offerVariants"][0]["price"]["value"]["currencyCode"] = "USD"
    elif mode == "invalid_price":
        next(iter(a["offers"]["actual"].values()))["offerVariants"][0]["price"] = None
    elif mode == "wrong_id":
        next(iter(b["offers"]["actual"].values()))["id"] = "mismatch"
    elif mode == "mixed_legs":
        next(iter(b["offers"]["actual"].values()))["routeIds"].reverse()
    elif mode == "missing_segment":
        route = next(iter(b["offers"]["actual"].values()))["routeIds"][1]
        b["dictionary"]["common"]["routes"][route]["segmentIds"] = []
    elif mode == "bad_quantity":
        b["summary"]["offersCurrentAmount"] = 8.0
    snap = snapshot(a, b)
    if mode == "untrusted_origin":
        snap.json_payloads[0] = ("https://wrong.example/avia/offers/v2", snap.json_payloads[0][1])
    elif mode == "missing_start":
        snap.json_payloads.pop(0)
    elif mode == "blocked":
        snap.blocked = True
    elif mode == "wrong_class":
        snap.url = snap.url.replace("class=Y", "class=C")
    elif mode == "malformed_date":
        snap.url = snap.url.replace("08122026", "31022026")
    elif mode == "wrong_origin":
        snap.url = snap.url.replace("avia.tutu.ru", "avia.tutu.ru.example")
    elif mode == "wrong_endpoint":
        snap.json_payloads[0] = (API.replace("offers-api", "other"), snap.json_payloads[0][1])
    assert not results_complete(snap)
    assert not parse_tutu(snap, QUERY)


@pytest.mark.parametrize("mode", ["return", "destination", "departure", "oneway", "passengers", "airport"])
def test_verify_both_legs(mode):
    snap = snapshot(*pages())
    if mode == "return":
        q = replace(QUERY, return_date=date(2026, 12, 14))
        snap.url = build_url(SITE, q, CITIES)
    elif mode == "destination":
        q = QUERY
        snap.url = build_url(SITE, q, {**CITIES, "destination_id": "491"})
    elif mode == "departure":
        q = replace(QUERY, depart=date(2026, 12, 10))
    elif mode == "oneway":
        q = replace(QUERY, return_date=None)
        snap.url = build_url(SITE, q, CITIES)
    elif mode == "airport":
        q = replace(QUERY, origin="LED")
    else:
        q = replace(QUERY, adults=2)
    assert not parse_tutu(snap, q)


@pytest.mark.asyncio
async def test_partial_does_not_claim_completeness(tmp_path):
    a, b = pages()
    for chunk in (a, b):
        chunk["summary"]["offersCurrentAmount"] = chunk["summary"]["offersTotalAmount"] = 81
    snap = snapshot(a, b)
    assert not results_complete(snap)
    offers, _, partial = await _process_snapshot(SITE, snap, QUERY, Settings(sites=[SITE], storage_dir=tmp_path))
    assert partial and len(offers) == 8


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_CHROMIUM_TESTS") != "1", reason="нужен Chromium")
@pytest.mark.parametrize("mode", ["ok", "captcha", "notice", "401", "403", "429", "unknown_layout"])
async def test_sort_and_stop_in_real_chromium(monkeypatch, mode):
    first, second = pages()
    original = Browser.new_context
    events = []
    page_html = """
        <style>
            body { height: 7000px }
            header { display:flex; gap:8px }
            [role=button] { height:48px; min-width:48px }
        </style>
        <header><div><div role="button" onclick="menu.hidden=false"></div></div>
        <div><div role="button">Фильтры</div></div></header>
        <section id="menu" hidden> <span>Сначала рекомендованные</span>
        <button onclick="sort()">Сначала дешёвые</button></section>
        <script>
            function load(i){ return fetch('https://offers-api.tutu.ru/avia/offers/v2?page='+i) }
            function sort(){ menu.hidden=true; load(0) }
            addEventListener('scroll', () => load(1), {once:true})
        </script>"""
    if mode == "unknown_layout":
        page_html = page_html.replace("Фильтры", "Меню")
    if mode == "captcha":
        page_html += '<div id="captcha">Проверка</div>'
    if mode == "notice":
        page_html += "<p>Доступ ограничен</p>"

    async def handler(route):
        req = route.request
        events.append(req.url)
        assert req.method == "GET"
        if req.url == URL:
            await route.fulfill(body=page_html, content_type="text/html; charset=utf-8")
        elif "/avia/offers/v2" in req.url:
            headers = {"Access-Control-Allow-Origin": "https://avia.tutu.ru"}
            if mode in ("401", "403", "429"):
                await route.fulfill(status=int(mode), body="stop", headers=headers)
            else:
                await route.fulfill(json=[first if req.url.endswith("page=0") else second], headers=headers)
        else:
            await route.abort()

    async def offline(self, **kwargs):
        ctx = await original(self, service_workers="block", **kwargs)
        await ctx.route("**/*", handler)
        return ctx

    monkeypatch.setattr(Browser, "new_context", offline)
    if mode == "unknown_layout":
        with pytest.raises(ValueError, match="фильтров"):
            await _collect(replace(SITE, settle_ms=0), URL)
        assert events == [URL]
        return
    snap = await _collect(replace(SITE, settle_ms=0), URL)
    if mode == "ok":
        assert not snap.blocked and results_complete(snap)
        assert len(parse_tutu(snap, QUERY)) == 8
        assert len(events) == 3 and len(snap.json_payloads) == 2
        assert all("?" not in u for u, _ in snap.json_payloads)
    else:
        assert snap.blocked and not snap.json_payloads
        assert len(events) == (1 if mode in ("captcha", "notice") else 2)


@pytest.mark.asyncio
async def test_tutu_reports_upstream_unreachable_when_offers_api_fails():
    class FakeLocator:
        def filter(self, **kwargs):
            return self

        async def count(self):
            return 0

    class FakeReq:
        url = API + "?page=0"

    class FakePage:
        def __init__(self):
            self.url = URL
            self.listeners = {}

        def on(self, event, cb):
            self.listeners[event] = cb

        async def goto(self, url, **kwargs):
            self.url = url
            self.listeners["requestfailed"](FakeReq())

        async def evaluate(self, script):
            return False

        async def inner_text(self, sel, **kwargs):
            return "Авиа | Ищем билеты"

        async def wait_for_timeout(self, ms):
            pass

        def locator(self, sel):
            return FakeLocator()

    with pytest.raises(UpstreamUnreachableError):
        await read_tutu(FakePage(), URL, [], lambda: False, settle_ms=0)
