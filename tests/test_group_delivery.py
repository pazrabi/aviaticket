"""Доставка поездок в исходную тему. Telegram и поиск заменены локальными ответами."""

import time
from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from avia import charts
from avia.clouds.tracking import flight_filter
from avia.config import Settings, SiteConfig
from avia.criteria import SearchCriteria
from avia.models import Leg, Offer, Query, SiteResult
from avia.scheduler import Scheduler
from tests.test_bot_flow import RecordingBot

pytestmark = pytest.mark.asyncio

CHAT = -100800
TOPIC = 11
QUERY = Query("MOW", "AER", date(2027, 5, 17), adults=4)
OFFER = Offer(
    "test",
    40_000,
    airline="Россия",
    depart_time="10:40",
    arrive_time="14:25",
    transfers=0,
    baggage="с багажом",
    flight_numbers=["FV 1"],
    url="https://example.org/ticket",
)


@pytest_asyncio.fixture
async def bot(tmp_path):
    settings = Settings(
        sites=[SiteConfig("trial", "https://example.org", stage="trial")],
        tg_token="dummy",
        tg_open=True,
        storage_dir=tmp_path,
        trial_stage=True,
    )
    instance = RecordingBot(settings)
    instance.dialog.today = lambda: date(2027, 4, 8)
    try:
        yield instance
    finally:
        await instance.http.aclose()


def create(bot, *, chat=CHAT, thread=TOPIC, query=QUERY, offer=OFFER, pinned=False):
    store = bot.cloud.groups.store
    trip = store.create(
        chat,
        thread,
        44,
        query,
        "with",
        SearchCriteria(max_transfers=0),
        flight_filter(offer) if pinned else "",
        offer,
        time.time() - 7200,
    )
    store.set_message(trip.sub.id, 100 + trip.sub.id)
    return store.get(trip.sub.id)


def results(*offers):
    return [SiteResult("test", True, list(offers))]


def prices(bot, trip):
    return [p for _, p in bot.subs.price_series(trip.sub.id, 0)]


def scheduler(bot, search):
    return Scheduler(
        bot.subs, search, bot._scheduler_notify, today=bot.dialog.today, notify_card=bot.cloud.notify
    )


async def test_one_search_serves_private_and_group_with_independent_filters(bot):
    private = bot.subs.create(44, QUERY, "any", SearchCriteria())
    trip = create(bot)
    search = AsyncMock(
        return_value=results(
            replace(OFFER, price=27_000, transfers=1),
            replace(OFFER, price=28_000, baggage=None),
            replace(OFFER, price=30_000, baggage="без багажа"),
            replace(OFFER, price=36_400),
        )
    )
    task = scheduler(bot, search)
    task.prefilter = Mock(check=AsyncMock())
    assert await task.run_once() == 1
    task.prefilter.check.assert_not_awaited()
    search.assert_awaited_once_with(QUERY)
    assert bot.subs.last_price(private.id)[0] == 27_000
    assert prices(bot, trip) == [40_000, 36_400]
    assert [m for m, _ in bot.calls] == ["editMessageText", "sendMessage"]
    edit, note = [params for _, params in bot.calls]
    assert edit["chat_id"] == note["chat_id"] == CHAT
    assert edit["message_id"] == trip.message_id
    assert note["message_thread_id"] == TOPIC and not note["disable_notification"]
    assert "Экономия" in note["text"] and "900" in note["text"]
    assert not bot.subs.recent_searches(44) and not bot.subs.recent_searches(CHAT)


async def test_pinned_round_trip_waits_for_both_segments_and_keeps_last_measurement(bot):
    query = replace(QUERY, return_date=date(2027, 5, 23))
    back = Leg(airline="Россия", depart_time="14:00", arrive_time="17:30", transfers=0)
    exact = replace(OFFER, back=back)
    trip = create(bot, query=query, offer=exact, pinned=True)
    other = replace(exact, price=25_000, back=replace(back, depart_time="20:05"))
    assert await scheduler(bot, AsyncMock(return_value=results(other, OFFER))).run_once() == 0
    unavailable = bot.cloud.groups.store.get(trip.sub.id)
    assert not unavailable.available and unavailable.offer == exact
    assert prices(bot, trip) == [40_000]
    assert [m for m, _ in bot.calls] == ["editMessageText"]
    assert "Последняя цена" in bot.calls[0][1]["text"]
    assert await bot.cloud.groups.observe(
        unavailable.sub, results(other, replace(exact, price=37_000)), time.time()
    )
    assert bot.cloud.groups.store.get(trip.sub.id).available
    assert prices(bot, trip) == [40_000, 37_000]


async def test_silent_mode_still_updates_card_and_chart_but_ignores_outages_and_trial_sites(bot):
    trip = create(bot)
    groups = bot.cloud.groups
    groups.store.update_settings(trip.sub.id, "silent", 38_000)
    unavailable = [
        SiteResult("test", False, []),
        SiteResult("trial", True, [replace(OFFER, price=1)]),
        SiteResult("cache", True, [replace(OFFER, price=5)], cached=True),
    ]
    assert not await groups.observe(trip.sub, unavailable, time.time())
    assert not bot.calls and prices(bot, trip) == [40_000]
    trip = groups.store.get(trip.sub.id)
    assert trip.sub.last_checked_at > trip.observed_at and trip.available
    fresh = results(replace(OFFER, price=35_000), replace(OFFER, currency="EUR", price=100))
    assert not await groups.observe(trip.sub, unavailable + fresh, time.time())
    assert prices(bot, trip) == [40_000, 35_000]
    assert [m for m, _ in bot.calls] == ["editMessageText"]
    assert "Без уведомлений" in bot.calls[0][1]["text"]


async def test_manual_refresh_crosses_budget_and_throttles_all_members(bot, monkeypatch):
    trip = create(bot)
    bot.cloud.groups.store.update_settings(trip.sub.id, "budget", 39_900)
    search = AsyncMock(return_value=results(replace(OFFER, price=39_900)))
    monkeypatch.setattr(bot, "_scheduler_search", search)
    for user in (45, 46):
        await bot.handle_callback(
            {
                "id": str(user),
                "from": {"id": user},
                "data": f"grp:refresh:{trip.sub.id}",
                "message": {
                    "chat": {"id": CHAT, "type": "supergroup"},
                    "message_id": trip.message_id,
                    "is_topic_message": True,
                    "message_thread_id": TOPIC,
                },
            }
        )
    search.assert_awaited_once_with(QUERY)
    assert prices(bot, trip) == [40_000, 39_900]
    assert [m for m, _ in bot.calls] == [
        "answerCallbackQuery",
        "editMessageText",
        "sendMessage",
        "answerCallbackQuery",
    ]
    assert "в пределах бюджета" in bot.calls[2][1]["text"]
    assert "5 минут" in bot.calls[-1][1]["text"]


async def test_graph_first_measurement_and_group_only_series(bot, monkeypatch):
    trip = create(bot)
    other = create(bot, thread=TOPIC + 1, offer=replace(OFFER, price=999))
    render = Mock(wraps=charts.render_price_chart)
    monkeypatch.setattr("avia.charts.render_price_chart", render)
    groups = bot.cloud.groups
    await groups.chart(trip)
    render.assert_not_called()
    assert bot.calls[0][0] == "sendMessage" and "после второго замера" in bot.calls[0][1]["text"]
    groups.store.observe(trip.sub.id, replace(OFFER, price=39_900), time.time(), 40_000)
    await groups.chart(groups.store.get(trip.sub.id))
    render.assert_called_once()
    assert [p for _, p in render.call_args.args[0]] == [40_000, 39_900]
    assert prices(bot, other) == [999]
    assert bot.calls[-1][0] == "sendPhoto"
    assert bot.calls[-1][1]["files"]["photo"][1].startswith(b"\x89PNG")
    assert all(
        p["chat_id"] == CHAT and p["message_thread_id"] == TOPIC and p["disable_notification"]
        for _, p in bot.calls
    )


@pytest.mark.parametrize(
    "error,remove_all",
    [
        ("403 Forbidden: bot was kicked from the supergroup chat", True),
        ("400 Bad Request: message thread not found", False),
    ],
)
async def test_permanent_delivery_error_stops_only_affected_trips(bot, monkeypatch, error, remove_all):
    trip = create(bot)
    sibling = create(bot, thread=TOPIC + 1)
    separate = create(bot, chat=CHAT - 1)
    monkeypatch.setattr(bot, "call", AsyncMock(side_effect=RuntimeError(error)))
    groups = bot.cloud.groups
    assert not await groups.observe(trip.sub, results(OFFER), time.time())
    assert groups.store.get(trip.sub.id) is None
    assert (groups.store.get(sibling.sub.id) is None) == remove_all
    assert groups.store.get(separate.sub.id) == separate


async def test_deleted_card_replaced_in_same_topic_then_edited(bot, monkeypatch):
    trip = create(bot)
    groups = bot.cloud.groups
    real_call = bot.call

    async def missing(method, **params):
        if method == "editMessageText":
            raise RuntimeError("Bad Request: message to edit not found")
        return await real_call(method, **params)

    monkeypatch.setattr(bot, "call", missing)
    await groups.publish(trip)
    current = groups.store.get(trip.sub.id)
    assert current.message_id == bot.next_msg_id != trip.message_id
    assert bot.calls[-1][1]["message_thread_id"] == TOPIC and bot.calls[-1][1]["disable_notification"]
    monkeypatch.setattr(bot, "call", real_call)
    await groups.publish(current)
    assert bot.calls[-1][0] == "editMessageText" and bot.calls[-1][1]["message_id"] == current.message_id


async def test_failed_notification_retried_without_resetting_price_baseline(bot, monkeypatch):
    trip = create(bot)
    groups = bot.cloud.groups
    real_call = bot.call

    async def fail_alert(method, **params):
        if method == "sendMessage":
            raise RuntimeError("Temporary Telegram error")
        return await real_call(method, **params)

    monkeypatch.setattr(bot, "call", fail_alert)
    lowered = results(replace(OFFER, price=37_000))
    assert await scheduler(bot, AsyncMock(return_value=lowered)).run_once() == 0
    pending = groups.store.get(trip.sub.id)
    assert pending.offer.price == 37_000 and pending.baseline == 40_000
    assert pending.sub.last_notified_price is None
    monkeypatch.setattr(bot, "call", real_call)
    assert await groups.observe(pending.sub, lowered, time.time())
    sent = groups.store.get(trip.sub.id)
    assert sent.baseline == sent.sub.last_notified_price == 37_000
    assert not await groups.observe(sent.sub, lowered, time.time())
    assert [m for m, _ in bot.calls].count("sendMessage") == 1


async def test_pending_search_cannot_override_new_filters_or_record_old_price(bot):
    trip = create(bot)
    store = bot.cloud.groups.store

    async def change_during_search(query):
        store.update_filters(trip.sub.id, "any", SearchCriteria())
        return results(replace(OFFER, price=35_000))

    assert await scheduler(bot, change_during_search).run_once() == 0
    current = store.get(trip.sub.id)
    assert current.offer is None and current.sub.last_checked_at is None
    assert not prices(bot, trip) and not bot.calls


async def test_manual_check_finishing_first_prevents_older_scheduled_measurement(bot):
    trip = create(bot)

    async def finish_manual_check(query):
        await bot.cloud.groups.observe(trip.sub, results(replace(OFFER, price=34_000)), time.time())
        return results(replace(OFFER, price=32_000))

    assert await scheduler(bot, finish_manual_check).run_once() == 0
    assert prices(bot, trip) == [40_000, 34_000]
    assert [m for m, _ in bot.calls] == ["editMessageText", "sendMessage"]
