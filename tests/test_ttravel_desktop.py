"""Выдача Т-Путешествий на серверах. Сетевых запросов нет."""

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from avia import chrome_worker as worker
from avia.collector import Snapshot, _has_flight_list
from avia.config import ChromeWorker, load_sites
from avia.models import Query
from avia.parsers.ttravel import parse_ttravel
from avia.sites import build_url

SITE = next(s for s in load_sites() if s.name == "ttravel")
OUT = Query("KUF", "MOW", date(2026, 12, 10))
RETURN = Query("KUF", "SVO", OUT.depart, return_date=date(2026, 12, 17))
FIXTURES = Path(__file__).parent / "fixtures" / "ttravel"


@pytest.mark.parametrize("query, fixture, expected", [
    (OUT, "search_ow_kuf_mow_1210.json", 60),
    # 29 из 191 тарифов затрагивают Домодедово хотя бы в одном направлении.
    (RETURN, "search_rt_kuf_svo_1210_1217.json", 162),
    (replace(RETURN, destination="MOW"), "search_rt_kuf_svo_1210_1217.json", 191),
])
@pytest.mark.asyncio
async def test_desktop_query_is_identical_on_worker_and_coordinator(monkeypatch, query, fixture, expected):
    source = (FIXTURES / fixture).read_text()
    request = worker._request(SITE, query, None)
    _, url = worker._decode_request(request, [SITE], {"ttravel"})
    assert url.startswith("https://t-travel.ru/travel/flights/")
    assert build_url(SITE, query).startswith("https://www.tbank-online.com/")
    assert _has_flight_list(source)

    async def fetch(url_arg, site, **kwargs):
        assert url_arg == url and kwargs["desktop"]
        return Snapshot(url, "", [("https://t-travel.ru/api/startStreaming?sessionId=test", source)])

    monkeypatch.setattr(worker, "fetch_snapshot", fetch)
    snap = await worker.collect(ChromeWorker("test", "local", ("ttravel",)), SITE, query, None)
    assert snap.desktop and "sessionId" not in snap.json_payloads[0][0]
    offers = parse_ttravel(snap, query)
    assert len(offers) == expected
    assert all(o.url == url and o.currency == "RUB" and bool(o.back) == bool(query.return_date) for o in offers)
    assert not parse_ttravel(snap, replace(query, depart=date(2025, 12, 10)))
    assert not parse_ttravel(snap, replace(query, destination="LED"))
    if query.return_date:
        assert offers.skipped == (29 if query.destination == "SVO" else 0)
        assert not parse_ttravel(snap, replace(query, return_date=date(2026, 12, 18)))
        assert not parse_ttravel(snap, OUT)
    assert not worker.supported(SITE, replace(query, adults=2))


def test_wrong_currency_is_excluded_from_desktop_fares():
    data = json.loads((FIXTURES / "search_ow_kuf_mow_1210.json").read_text())
    data["payload"]["offers"][0]["price"]["currency"] = "USD"
    snap = Snapshot("https://t-travel.ru/travel/flights/", "", [("startStreaming", json.dumps(data))], desktop=True)
    offers = parse_ttravel(snap, OUT)
    assert len(offers) == 59 and offers.skipped == 1
    assert all(o.currency == "RUB" for o in offers)


@pytest.mark.parametrize("body", ["{", "null", "[]", "{}", '{"payload":{"offers":[],"flights":[]}}'])
def test_incomplete_stream_does_not_finish_search(body):
    assert not _has_flight_list(body)


@pytest.mark.asyncio
async def test_another_destination_or_host_is_rejected(monkeypatch):
    url = worker._desktop_url(SITE, OUT, None)
    for changed in (url.replace("KUF-MOW", "KUF-LED"), url.replace("t-travel.ru", "example.test")):
        async def fetch(*args, target=changed, **kwargs):
            return Snapshot(target, "")

        monkeypatch.setattr(worker, "fetch_snapshot", fetch)
        with pytest.raises(worker.WorkerError):
            await worker._collect(SITE, url)
