"""Договор SSH-сборщика, валидация задания и управление страницей без запросов в сеть."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
import sys

import pytest

from avia import chrome_worker as worker
from avia.chrome_city import read_city
from avia.collector import Snapshot, UpstreamUnreachableError
from avia.config import ChromeWorker, load_sites
from avia.models import Query
from avia.sites import build_url

CITY = next(s for s in load_sites() if s.name == "city_travel")
Q = Query("MOW", "LED", date(2027, 1, 26))
URL = build_url(CITY, Q)
REMOTE = ChromeWorker("bulgaria", "avia-bg", (CITY.name,))


@pytest.mark.parametrize("kind,code", [
    (asyncio.TimeoutError, "job_timeout"),
    (worker.BrowserTimeout, "browser_timeout"),
    (worker.BrowserError, "browser_error"),
    (worker.WorkerError, "snapshot_rejected"),
    (UpstreamUnreachableError, "upstream_unreachable"),
    (ValueError, "page_unexpected"),
])
def test_worker_failure_is_a_fixed_code_without_exception_data(monkeypatch, kind, code):
    async def fail(*args):
        raise kind("private page details")

    monkeypatch.setattr(worker, "_collect", fail)
    reply = worker._job_reply(CITY, URL)
    assert json.loads(reply) == {"error": code}
    with pytest.raises(worker.WorkerError) as err:
        worker._decode_reply(reply, URL)
    assert str(err.value) == worker._JOB_ERRORS[code]


def test_worker_does_not_send_oversized_results(monkeypatch):
    async def fetch(*args):
        return Snapshot(URL, "x" * 250)

    monkeypatch.setattr(worker, "_collect", fetch)
    monkeypatch.setattr(worker, "MAX_REPLY", 100)
    assert json.loads(worker._job_reply(CITY, URL)) == {"error": "reply_too_large"}


@pytest.mark.parametrize("code", ["job_failed", "private text", ["job_timeout"]])
def test_unrecognized_error_never_becomes_a_ticket_or_a_log_message(code):
    reply = worker._encode({"error": code, "blocked": False, "text": "OK", "payloads": []})
    with pytest.raises(worker.WorkerError, match="^Сборщик не смог обработать запрос$"):
        worker._decode_reply(reply, URL)


def test_job_no_url_or_secrets_and_rebuilt_from_worker_config():
    request = worker._request(CITY, Q, None)
    assert set(json.loads(request)) == {
        "site", "origin", "destination", "depart", "return_date", "adults", "currency", "extra"
    }
    assert b"https" not in request
    assert worker._decode_request(request, [CITY], {CITY.name}) == (CITY, URL)
    with pytest.raises(ValueError):
        worker._decode_request(request, [CITY], set())
    with pytest.raises(ValueError):
        worker._decode_request(request, [replace(CITY, enabled=False)], {CITY.name})
    with pytest.raises(ValueError):
        worker._decode_request(b" " * (worker.MAX_REQUEST + 1), [CITY], {CITY.name})


@pytest.mark.parametrize("changes", [
    {"url": "http://localhost/"}, {"site": "unknown"}, {"site": "aviasales_cache"},
    {"origin": "../"}, {"destination": "MOW"}, {"destination": "LED/other"},
    {"currency": "USD"}, {"adults": 2}, {"adults": True}, {"depart": "2027-02-31"},
    {"return_date": "2027-01-21"}, {"extra": {"origin": "AAA"}},
    {"extra": {"destination_id": "&foo=bar"}},
])
def test_bad_request_not_launched(changes):
    job = json.loads(worker._request(CITY, Q, None))
    with pytest.raises(ValueError):
        worker._decode_request(json.dumps({**job, **changes}).encode(), [CITY], {CITY.name})


@pytest.mark.parametrize("data", [
    {"error": "job_failed"}, {"text": "OK", "payloads": []}, {"blocked": 1},
    {"blocked": False, "text": "OK", "payloads": [["bad"]]},
    {"blocked": False, "text": [], "payloads": []},
])
def test_invalid_reply(data):
    with pytest.raises(worker.WorkerError):
        worker._decode_reply(json.dumps(data).encode(), URL)


def test_reply_ignores_remote_url_and_blocked_body():
    raw = worker._encode({"blocked": True, "text": "irrelevant", "payloads": [], "url": "https://example.net"})
    snap = worker._decode_reply(raw, URL)
    assert snap.blocked and snap.url == URL and not snap.text
    assert worker._decode_reply(worker._encode({"blocked": False, "text": "captcha", "payloads": []}), URL).blocked


@pytest.mark.asyncio
async def test_local_is_headless_and_discards_replay(monkeypatch):
    async def fetch(url, site, **kwargs):
        assert url == URL and site.replay_post is None
        assert kwargs == {"headless": True, "desktop": True}
        return Snapshot(url, "OK", [("https://example.org/other", "private")])

    monkeypatch.setattr(worker, "fetch_snapshot", fetch)
    local = replace(REMOTE, target="local")
    snap = await worker.collect(local, replace(CITY, replay_post={"set": {}}), Q, None)
    assert snap.desktop and snap.text == "OK" and not snap.json_payloads


@pytest.mark.asyncio
async def test_not_accepted_after_redirect(monkeypatch):
    async def fetch(url, site, **kwargs):
        return Snapshot(url.replace("2027", "2028"), "OK")

    monkeypatch.setattr(worker, "fetch_snapshot", fetch)
    with pytest.raises(worker.WorkerError):
        await worker._collect(CITY, URL)
    with pytest.raises(worker.WorkerError):
        await worker._collect(CITY, URL + "?date=2027-10-19")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "not_ready", "invalid", "cancel"])
async def test_remote_subprocess_protocol(mode, tmp_path, monkeypatch):
    # Реальный дочерний процесс с двусторонними pipe, без SSH-соединения.
    path = tmp_path / "accepted"
    script = """
import json, sys, pathlib, time
mode = sys.argv[1]
print("bad" if mode == "not_ready" else "aviaticket-chrome/1", flush=True)
data = sys.stdin.buffer.readline()
if data:
    pathlib.Path(sys.argv[2]).write_bytes(data)
if mode == "cancel":
    time.sleep(20)
print("oops" if mode == "invalid" else json.dumps({"blocked":False, "text":"RUB", "payloads":[]}))
"""
    original = asyncio.create_subprocess_exec
    children = []

    async def start(*args, **kwargs):
        assert args[0] == "ssh" and args[-2:] == ("avia-bg", "avia-chrome-worker")
        assert "-oStrictHostKeyChecking=yes" in args
        assert "-oForwardAgent=no" in args
        assert all("MOW" not in s and "LED" not in s for s in args)
        proc = await original(sys.executable, "-B", "-c", script, mode, str(path), **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    task = asyncio.create_task(worker.collect(REMOTE, CITY, Q, None))
    if mode == "cancel":
        for _ in range(150):
            if path.exists():
                break
            await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif mode == "ok":
        snap = await task
        assert snap.desktop and snap.url == URL and snap.text == "RUB"
    else:
        expected = worker.Unavailable if mode == "not_ready" else worker.WorkerError
        with pytest.raises(expected):
            await task
    assert len(children) == 1 and children[0].returncode is not None
    if mode == "not_ready":
        assert not path.exists()
    else:
        assert path.read_bytes() == worker._request(CITY, Q, None)


class StubPage:
    def __init__(self):
        self.clicks = []
        self.visits = []
        self.currency = "USD"
        self.shown = 1

    async def goto(self, url, **kwargs):
        self.visits.append(url)
        self.url = url

    async def evaluate(self, script):
        return False

    async def inner_text(self, name, **kwargs):
        if self.url == URL:
            return "RUB\nВсе 2 варианта\n" + "Купить\n" * self.shown
        return "Меню\n" + self.currency

    def get_by_text(self, label, **kwargs):
        self.label = label if isinstance(label, str) else "Показать ещё"
        return self

    async def all(self):
        return [self]

    async def is_visible(self):
        return True

    async def click(self, **kwargs):
        self.clicks.append(self.label)
        if self.label == "Готово":
            self.currency = "RUB"
        elif self.label == "Показать ещё":
            self.shown = 2

    async def wait_for_timeout(self, ms):
        pass


@pytest.mark.asyncio
async def test_currency_and_expand():
    page = StubPage()
    snap = await read_city(page, URL, lambda: False)
    assert page.visits == ["https://city.travel/", URL]
    assert page.clicks == ["USD", "Валюта / Currency", "RUB", "Готово", "Показать ещё"]
    assert snap.desktop and not snap.blocked and snap.text.count("Купить") == 2


@pytest.mark.asyncio
async def test_block_on_start_no_second_navigation():
    page = StubPage()
    snap = await read_city(page, URL, lambda: True)
    assert snap.blocked and not page.clicks
    assert page.visits == ["https://city.travel/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,code", [
    (worker.BrowserTimeout, "browser_timeout"),
    (worker.BrowserError, "browser_error"),
    (UpstreamUnreachableError, "upstream_unreachable"),
    (ValueError, "page_unexpected"),
])
async def test_local_worker_maps_known_errors_without_leaking_details(monkeypatch, kind, code):
    async def fail(*args):
        raise kind("secret page text")

    monkeypatch.setattr(worker, "_collect", fail)
    local = replace(REMOTE, target="local")
    with pytest.raises(worker.WorkerError) as err:
        await worker.collect(local, CITY, Q, None)
    assert str(err.value) == worker._JOB_ERRORS[code]
    assert "secret" not in str(err.value)


@pytest.mark.asyncio
async def test_city_preserves_loaded_cards_on_expand_timeout():
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    class SlowExpandPage(StubPage):
        def __init__(self):
            super().__init__()
            self.search_reads = 0

        async def inner_text(self, name, **kwargs):
            if self.url == URL:
                self.search_reads += 1
                if self.search_reads == 1:
                    return "RUB\nВсе 2 варианта\nКупить\n"
                raise PlaywrightTimeout("slow body")
            return "Меню\nRUB"

    page = SlowExpandPage()
    snap = await read_city(page, URL, lambda: False)
    assert not snap.blocked and snap.desktop and snap.text.count("Купить") == 1
