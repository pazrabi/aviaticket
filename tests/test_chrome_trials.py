"""Контрольные выдачи и отказ в доступе. Реальные сайты в тестах не используются."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Browser, async_playwright

from avia import chrome_trials as lab
from avia.chrome_worker import checked_snapshot
from avia.collector import DesktopTrace, Snapshot, check_captcha_dom
from avia.models import Leg, Offer, Query
from avia.yandex_ids import STATIC_CITIES

START = date(2027, 2, 16)
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("name", lab.SOURCES)
@pytest.mark.parametrize("case", range(1, 6))
def test_requests_are_fixed_and_need_no_keys(name, case):
    site, q, url = lab.request_for(name, START, case)
    assert q.adults == 1 and q.currency == "RUB"
    assert (q.return_date is not None) == (case in (3, 5))
    assert not site.replay_post
    assert urlsplit(url).netloc == lab.SOURCES[name][0]
    if name == "yandex_travel":
        assert f"fromId={STATIC_CITIES[q.origin]}" in url
        assert f"toId={STATIC_CITIES[q.destination]}" in url


@pytest.mark.parametrize(("site", "case"), [("aviasales_cache", 1), ("tutu", 1), ("kupibilet", 0), ("kupibilet", 6)])
def test_bad_request(site, case):
    with pytest.raises(ValueError):
        lab.request_for(site, START, case)


@pytest.fixture(params=[
    ("aviasales", ["results_partial_mow_ala.json", "results_final_mow_ala.json"], 10, 3),
    ("kupibilet", ["search_quick_mow_ala.json", "search_full_mow_ala.json"], 12, 8),
    ("yandex_travel", ["results_cont0_mow_ala.json", "results_cont_last_mow_ala.json"], 12, 12),
    ("ozon_travel", ["search_oneway_kuf_evn_0112_widget.json"], 1, 30),
], ids=lambda case: case[0])
def recorded(monkeypatch, request):
    name, files, day, count = request.param
    monkeypatch.setenv("OFFER_DATE_FROM_PAGE", "1")
    site, _, _ = lab.request_for(name, START, 1)
    folder = FIXTURES / name
    if name == "ozon_travel":
        q = Query("KUF", "EVN", date(2026, 12, day))
        endpoint = (folder / "widget_url.txt").read_text().strip()
    else:
        q = Query("MOW", "ALA", date(2026, 12, day))
        endpoint = "https://" + lab.SOURCES[name][0] + site.phone_capture_json[0] + "?session=private"
    url = lab.build_url(site, q, {"origin_id": STATIC_CITIES[q.origin], "destination_id": STATIC_CITIES[q.destination]})
    snap = Snapshot(url, "", [(endpoint, (folder / file).read_text()) for file in files], desktop=True)
    return site, q, snap, count


def test_saved_responses_after_worker_cleanup(recorded):
    site, q, snap, count = recorded
    name, url = site.name, snap.url
    sanitized = checked_snapshot(site, url, snap)
    for address, _ in sanitized.json_payloads:
        assert urlsplit(address).query == ("widgetStateId=aviaSearchResult" if name == "ozon_travel" else "")
        assert "private" not in address
    result = lab.assess(site, q, url, snap)
    assert result["outcome"] == "complete"
    assert result["valid"] == result["parsed"] == count and result["minimum"] > 0
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("uri", [
    "https://another.invalid/?widgetStateId=aviaSearchResult-secret",
    "https://www.ozon.ru/?other=aviaSearchResult-secret",
    "https://www.ozon.ru/?widgetStateId=aviaSearchResult-secret&widgetStateId=other",
    "https://www.ozon.ru/?widgetStateId=aviaSearchResult-secret&widgetStateId=",
    "https://www.ozon.ru/?widgetStateId=aviaSearchResultsExperimental",
])
def test_ozon_never_forwards_unknown_query(uri):
    site, _, url = lab.request_for("ozon_travel", START, 1)
    clean = checked_snapshot(site, url, Snapshot(url, "", [(uri, "{}")], desktop=True))
    assert not urlsplit(clean.json_payloads[0][0]).query


def test_price_dates_and_shape():
    q = Query("MOW", "LED", START, return_date=date(2027, 2, 20))
    o = Offer("aviasales", 4000, depart_at="2027-02-16T08:30", back=Leg(depart_at="2027-02-20T21:40"))
    assert lab.valid_offer(o, o.site, q)
    for bad in (replace(o, currency="USD"), replace(o, price=0), replace(o, price=True),
                replace(o, depart_at=None), replace(o, back=None), replace(o, back=Leg(depart_at="2027-02-19T13:00"))):
        assert not lab.valid_offer(bad, o.site, q)
    assert not lab.valid_offer(o, o.site, replace(q, return_date=None))


def test_dropped_records_make_response_incomplete(monkeypatch):
    from avia.parsers import ParsedOffers

    site, q, url = lab.request_for("aviasales", START, 1)
    sample = Offer(site.name, 4000, depart_at="2027-02-16T08:30")
    parsed = ParsedOffers([sample], total=2, skipped=1)
    monkeypatch.setitem(lab.PARSERS, site.name, lambda *_: parsed)
    snap = Snapshot(url, "", [("https://www.aviasales.ru/search/v3.2/results", '{"is_over":true}')], desktop=True)
    result = lab.assess(site, q, url, snap)
    assert result["outcome"] == "partial" and result["skipped"] == 1
    assert result["valid"] == 1 and result["minimum"] == 4000


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", [None, "dom"])
async def test_timeout_keeps_detected_restriction(monkeypatch, signal):
    site, q, url = lab.request_for("aviasales", START, 1)

    async def cancel(*_args, trace, **_kwargs):
        trace.signal = signal
        trace.phase = "navigation"
        raise lab.asyncio.TimeoutError

    monkeypatch.setattr(lab, "fetch_snapshot", cancel)
    result = await lab.trial(site, q, url)
    assert result["phase"] == "navigation"
    assert result["outcome"] == ("restricted" if signal else "timeout")
    assert result["signal"] == signal


def test_redirect_and_block_discard_payloads():
    s, q, url = lab.request_for("aviasales", START, 1)
    snap = Snapshot(url.replace("KUF", "LED"), "", [], desktop=True)
    assert lab.assess(s, q, url, snap) == {"outcome": "redirect"}
    assert lab.assess(s, q, url, replace(snap, blocked=True)) == {"outcome": "restricted"}


def test_diagnostics_discard_identifiers_and_distinguish_http_errors():
    site, _, _ = lab.request_for("kupibilet", START, 1)
    trace = lab.Observation()
    for url, status, nav in [
        ("https://www.kupibilet.ru/?session=secret", 200, True),
        ("https://another.invalid/metrics", 403, False),
        ("https://api.kupibilet.ru/frontend_search?session=secret", 429, False),
    ]:
        trace.observe(SimpleNamespace(url=url, status=status, headers={}, frame=SimpleNamespace(parent_frame=None),
                                      request=SimpleNamespace(is_navigation_request=lambda nav=nav: nav)), site)
    assert trace.document == 200 and trace.denial == 429 and trace.resource == "results"
    assert "secret" not in str(trace)


@pytest.mark.parametrize(("value", "expected"), [
    ("", None), ("-30", None), ("one minute", None), (" 600 ", 700),
    ("Thu, 01 Jan 1970 01:00:00 GMT", 3600),
])
def test_retry_after(value, expected):
    assert lab.retry_until(value, 100) == expected


def test_iframe_does_not_replace_main_status_and_longest_wait_wins():
    site, _, url = lab.request_for("aviasales", START, 1)
    trace = lab.Observation(document=200)
    for hours in (2, 1):
        trace.observe(SimpleNamespace(
            url=url, status=429, frame=SimpleNamespace(parent_frame=object()),
            headers={"retry-after": f"Thu, 01 Jan 1970 0{hours}:00:00 GMT"},
            request=SimpleNamespace(is_navigation_request=lambda: True),
        ), site)
    assert trace.document == 200 and trace.denial == 429
    assert trace.resume_at == 7200


def intercept(monkeypatch, handler):
    original = Browser.new_context

    async def offline(self, **kwargs):
        ctx = await original(self, service_workers="block", **kwargs)
        await ctx.route("**/*", handler)
        return ctx

    monkeypatch.setattr(Browser, "new_context", offline)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_CHROMIUM_TESTS") != "1", reason="нужен Chromium")
async def test_browser_to_prices_without_network(monkeypatch, recorded):
    site, q, snap, count = recorded
    pending = list(snap.json_payloads)
    marker = "?widgetStateId=aviaSearchResult-private" if site.name == "ozon_travel" else site.phone_capture_json[0]
    endpoint = "/api/widget" + marker if marker.startswith("?") else marker

    async def handler(route):
        if route.request.url == snap.url:
            script = f"for (let i=0;i<{len(pending)};i++) await (await fetch('{endpoint}')).text()"
            body = f"<body>Билеты<script>(async()=>{{{script}}})()</script></body>"
            await route.fulfill(body=body, content_type="text/html; charset=utf-8")
        elif pending and endpoint in route.request.url:
            await route.fulfill(body=pending.pop(0)[1], content_type="application/json")
        else:
            await route.abort()

    intercept(monkeypatch, handler)
    result = await lab.trial(replace(site, settle_ms=1800, scrolls=0), q, snap.url)
    assert not pending
    assert result["outcome"] == "complete" and result["valid"] == count
    assert result["result_responses"] == len(snap.json_payloads)
    assert "private" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_CHROMIUM_TESTS") != "1", reason="нужен Chromium")
@pytest.mark.parametrize(("status", "text", "outcome", "signal"), [
    (403, "Forbidden", "http_403", "http"), (429, "Wait", "http_429", "http"),
    (200, "<div id='captcha'>Check</div>", "restricted", "dom"),
    (200, "Подтвердите, что вы не робот", "restricted", "text"),
    (200, "Проверка безопасности", "restricted", "page"), (200, "Results", "no_results", None),
])
async def test_real_browser_observer(monkeypatch, status, text, outcome, signal):
    calls = []

    async def handler(route):
        calls.append(route.request.url)
        await route.fulfill(status=status, body=text, content_type="text/html; charset=utf-8")

    intercept(monkeypatch, handler)
    site, q, url = lab.request_for("aviasales", START, 1)
    result = await lab.trial(replace(site, settle_ms=0, scrolls=0), q, url)
    assert calls == [url]
    assert result["document"] == status and result["outcome"] == outcome
    assert result["signal"] == signal
    assert result["dom_evidence"] == ("element" if signal == "dom" else None)
    assert url not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_CHROMIUM_TESTS") != "1", reason="нужен Chromium")
async def test_dom_evidence_never_relaxes_stop_condition():
    cases = [
        ("<div>Обычная выдача</div>", None),
        ("<script id='captcha-private'></script>", "asset"),
        ("<div hidden class='captcha-private'>Проверка</div>", "hidden"),
        ("<div style='opacity:0' data-captcha='private'>Проверка</div>", "hidden"),
        ("<script id='captcha'></script><div class='captcha'>Проверка</div>", "element"),
        ("<div id='captcha'>Подтвердите, что вы не робот</div>", "prompt"),
        ("<div id='captcha'></div><div>Я не робот</div>", "prompt"),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.route("**/*", lambda route: route.abort())
            for markup, evidence in cases:
                await page.set_content(markup)
                trace = DesktopTrace(lambda _: None)
                assert await check_captcha_dom(page) is bool(evidence)
                assert await check_captcha_dom(page, trace) is bool(evidence)
                assert trace.dom_evidence == evidence
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_dom_evidence_rejects_unexpected_values():
    trace = DesktopTrace(lambda _: None)
    page = SimpleNamespace(evaluate=lambda *_: "private-page-contents")
    assert await check_captcha_dom(page, trace)
    assert trace.dom_evidence is None
    assert "private" not in repr(trace)
