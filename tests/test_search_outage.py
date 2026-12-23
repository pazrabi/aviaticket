from datetime import date
import json
import logging

import pytest

from avia.criteria import SearchCriteria
from avia.formatting import build_compact_report, build_report
from avia.models import Query, SiteResult
from avia.search_outage import OUTAGE_MESSAGE, log_search_unavailable, search_unavailable
from tests.test_search_refund import FakeSearch, all_down, deep, live, make_bot, one_ok_no_flights

Q = Query("LED", "GYD", date(2026, 12, 20))


def test_unavailable_distinguishes_success_unsupported_and_pending():
    unsupported = SiteResult("x", False, [], error="сайт не ищет по отдельному аэропорту")
    failed = SiteResult("y", False, [], error="таймаут")
    assert search_unavailable([unsupported, failed])
    assert not search_unavailable([unsupported])
    assert not search_unavailable([failed], ["still_searching"])
    assert not search_unavailable(one_ok_no_flights())
    assert OUTAGE_MESSAGE in build_compact_report(Q, [unsupported, failed], SearchCriteria())[0][0]
    assert OUTAGE_MESSAGE in build_report(Q, [unsupported, failed])[0][0]
    assert OUTAGE_MESSAGE not in build_compact_report(Q, [unsupported], SearchCriteria())[0][0]
    assert OUTAGE_MESSAGE not in build_compact_report(Q, one_ok_no_flights(), SearchCriteria())[0][0]


def test_diagnostics_do_not_include_raw_error_or_url(caplog):
    failed = SiteResult("site", False, [], error="таймаут token=secret", page_url="https://site/?token=secret")
    with caplog.at_level(logging.WARNING, logger="avia.bot"):
        log_search_unavailable(Q, [failed], "12345678", "live")
    event = caplog.records[-1].message
    assert "secret" not in event and "https://" not in event
    assert json.loads(event.split(" ", 1)[1])["sites"][0]["error_type"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("run,mode", [(live, "live"), (deep, "deep")])
async def test_logged_only_for_user_facing_outage(tmp_path, monkeypatch, caplog, run, mode):
    bot = make_bot(tmp_path)
    search = FakeSearch(all_down)
    monkeypatch.setattr("avia.bot.search", search)
    caplog.set_level(logging.WARNING, logger="avia.bot")
    await run(bot)
    texts = [p.get("text", "") for m, p in bot.calls if m in {"editMessageText", "sendMessage"}]
    assert any(OUTAGE_MESSAGE in text for text in texts)
    assert not any("Изменить фильтры" in str(p.get("reply_markup")) for _, p in bot.calls)
    events = [r.message for r in caplog.records if r.message.startswith("search_unavailable ")]
    assert len(events) == 1
    event = json.loads(events[0].split(" ", 1)[1])
    assert event["mode"] == mode and event["origin"] == "MOW" and event["destination"] == "ALA"
    assert event["search_id"] and len(event["sites"]) == 2
    assert str(555) not in events[0]


@pytest.mark.asyncio
async def test_successful_empty_search_is_not_logged_as_outage(tmp_path, monkeypatch, caplog):
    bot = make_bot(tmp_path)
    monkeypatch.setattr("avia.bot.search", FakeSearch(one_ok_no_flights))
    caplog.set_level(logging.WARNING, logger="avia.bot")
    await live(bot)
    assert not any(r.message.startswith("search_unavailable ") for r in caplog.records)
