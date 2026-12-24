"""Проверка настоящего Chromium. Ответы подставлены до выхода в сеть."""
from __future__ import annotations

import os
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from playwright.async_api import Browser

from avia.chrome_worker import _collect
from avia.config import load_sites
from avia.models import Query
from avia.parsers.ttravel import parse_ttravel
from avia.sites import build_url

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_CHROMIUM_TESTS") != "1", reason="нужен установленный Chromium"),
]


def intercept(monkeypatch, handler):
    new_context = Browser.new_context

    async def offline(self, **kwargs):
        ctx = await new_context(self, service_workers="block", **kwargs)
        await ctx.route("**/*", handler)
        return ctx

    monkeypatch.setattr(Browser, "new_context", offline)


@pytest.mark.parametrize("status", [403, 429, 200])
async def test_stop_before_search_on_access_block(monkeypatch, status):
    urls = []

    async def handler(route):
        urls.append(route.request.url)
        html = "<div id='captcha'>Please verify</div>" if status == 200 else "RUB"
        await route.fulfill(status=status, body=html, content_type="text/html")

    intercept(monkeypatch, handler)
    site = next(s for s in load_sites() if s.name == "city_travel")
    url = build_url(site, Query("MOW", "LED", date(2027, 1, 26)))
    snap = await _collect(site, url)
    assert snap.blocked and not snap.text and not snap.json_payloads
    assert urls == ["https://city.travel/"]


async def test_other_authorized_desktop_site_with_large_json(monkeypatch):
    site = next(s for s in load_sites() if s.name == "ttravel")
    site = replace(site, settle_ms=600, scrolls=0)
    q = Query("KUF", "MOW", date(2026, 12, 10))
    url = build_url(site, q)
    fixture = Path(__file__).parent / "fixtures" / "ttravel" / "search_ow_kuf_mow_1210.json"
    assert fixture.stat().st_size > 400_000

    async def handler(route):
        if route.request.url == url:
            html = """<body>Билеты<script>
                fetch('/api/startStreaming?sessionId=demo');
                fetch('/api/private');
            </script></body>"""
            await route.fulfill(body=html, content_type="text/html")
        elif "/api/startStreaming" in route.request.url:
            await route.fulfill(body=fixture.read_bytes(), content_type="application/json")
        else:
            await route.fulfill(body='{"other":true}', content_type="application/json")

    intercept(monkeypatch, handler)
    snap = await _collect(site, url)
    assert not snap.blocked and snap.desktop
    assert len(snap.json_payloads) == 1
    assert "sessionId" not in snap.json_payloads[0][0]
    assert len(parse_ttravel(snap, q)) == 60
