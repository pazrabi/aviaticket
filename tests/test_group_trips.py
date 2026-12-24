"""Два участника и организатор. Настоящие точки входа Telegram, HTTP только через MockTransport."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import date

import httpx
import pytest
import pytest_asyncio

from avia.bot import Bot
from avia.clouds.tracking import flight_filter
from avia.config import Settings
from avia.dialog import Step
from avia.offers import compute_offer_id
from tests.test_clouds import MORNING, NIGHT, TRIP, Telegram, results

pytestmark = pytest.mark.asyncio
CHAT = -1003456


class GroupChat(Telegram):
    def __init__(self):
        super().__init__()
        self.admins = {31}
        self.can_join = True
        self.responses = []
        self.profile_calls = 0

    def request(self, req):
        method = req.url.path.split("/")[-1]
        if method == "getMe":
            self.profile_calls += 1
            result = {"id": 99, "username": "AviaTestBot", "can_join_groups": self.can_join}
            return httpx.Response(200, json={"ok": True, "result": result})
        if method == "getChatAdministrators":
            assert json.loads(req.content)["chat_id"] < 0
            admins = [{"user": {"id": uid}, "status": "administrator"} for uid in self.admins]
            return httpx.Response(200, json={"ok": True, "result": admins})
        if method == "answerCallbackQuery":
            self.responses.append(json.loads(req.content).get("text"))
        return super().request(req)

    @staticmethod
    def msg(user=11, chat=CHAT, thread=28, mid=500):
        msg = {
            "chat": {"id": chat, "type": "supergroup"},
            "message_id": mid,
            "from": {"id": user, "first_name": f"<Участник {user}>"},
        }
        if thread:
            msg.update(message_thread_id=thread, is_topic_message=True)
        return msg

    async def group(self, text="", *, extra=None, **kw):
        await self.bot.handle({**self.msg(**kw), "text": text, **(extra or {})})

    async def hit(self, label="", *, data=None, **kw):
        kw.setdefault("mid", self.body["message_id"])
        msg = self.msg(**kw)
        await self.bot.handle_callback(
            {
                "message": msg,
                "id": "test",
                "from": msg["from"],
                "data": data or self.button(label)["callback_data"],
            }
        )

    async def share(self, flight=True):
        await self.say("LED MRV 21.01")
        await self.press("07:40")
        await self.press("Отслеживать в беседе")
        label = "Вылет" if flight else "Весь маршрут"
        url = self.button(label)["url"]
        assert url.startswith("https://t.me/AviaTestBot?startgroup=trip_")
        payload = url.split("=")[-1]
        assert payload.startswith("trip_") and len(payload) == 25
        return payload

    async def publish(self):
        token = await self.share()
        await self.group("/start@AviaTestBot " + token)
        await self.hit("Опубликовать")
        return self.bot.cloud.groups.store.list_active(CHAT, 28)[0]


@pytest_asyncio.fixture
async def tg(tmp_path, monkeypatch):
    api = GroupChat()
    api.bot = Bot(Settings(sites=[], tg_token="dummy", tg_open=True, storage_dir=tmp_path))
    await api.bot.http.aclose()
    api.bot.http = httpx.AsyncClient(transport=httpx.MockTransport(api.request))
    api.bot.dialog.today = lambda: date(2027, 1, 10)

    async def search(*args, **kwargs):
        return results(NIGHT, MORNING)

    monkeypatch.setattr("avia.bot.search", search)
    try:
        yield api
    finally:
        await api.bot.http.aclose()


async def test_group_entry_does_not_read_chat_or_open_private_history(tg):
    for text in ("Привет!", "/admin", "/history", "/start", "/tracking", "/price LED MRV 21.01"):
        await tg.group(text)
    assert not tg.sent and not tg.profile_calls
    await tg.group("/trips@SomeOtherBot")
    assert not tg.sent
    await tg.group(extra={"new_chat_members": [{"id": 99, "is_bot": True}]})
    assert tg.button("Создать поездку")["url"] == "https://t.me/AviaTestBot?start=group"
    assert tg.body["message_thread_id"] == 28 and tg.bot.users.get(11) is None
    await tg.say("/start group")
    assert tg.bot.dialog.sessions[11].step == Step.ORIGIN
    assert tg.bot.users.get(11) and tg.bot.users.get(CHAT) is None
    assert CHAT not in tg.bot.dialog.sessions


async def test_share_exact_flight_needs_author_and_same_topic(tg):
    token = await tg.share()
    await tg.group("/start@AviaTestBot " + token)
    assert tg.body["message_thread_id"] == 28 and "Петербург" not in tg.body["text"]
    publish = tg.button("Опубликовать")["callback_data"]
    assert tg.bot.subs.count_active(CHAT) == 0
    await tg.hit(data=publish, user=22)
    assert "автор" in tg.responses[-1]
    await tg.hit(data=publish, thread=35)
    await tg.hit(data=publish, chat=-111)
    assert tg.bot.subs.count_active(CHAT) == tg.bot.subs.count_active(-111) == 0
    mid = tg.body["message_id"]
    await tg.hit(data=publish)
    assert tg.method == "editMessageText" and tg.body["message_id"] == mid
    assert "Петербург" in tg.body["text"] and "07:40" in tg.body["text"]
    assert "23:10" not in tg.body["text"]
    (trip,) = tg.bot.cloud.groups.store.list_active(CHAT, 28)
    assert trip.sub.flight_filter == flight_filter(MORNING)
    assert trip.sub.query() == TRIP and trip.owner_id == 11
    await tg.hit(data=publish)
    assert tg.bot.subs.count_active(CHAT) == 1 and "устарела" in tg.responses[-1]
    assert not tg.bot.subs.list_active(11) and not tg.bot.subs.recent_searches(CHAT)
    assert tg.bot.subs.recent_searches(11)[0].query == TRIP
    await tg.hit("Билет", user=22)
    assert tg.button("К билету")["url"] == MORNING.url
    assert tg.body["message_thread_id"] == 28
    await tg.group("/trips@AviaTestBot", thread=35)
    assert len(tg.buttons) == 1


async def test_existing_group_copy_command_tracking_route_and_cancel(tg):
    token = await tg.share(flight=False)
    command = tg.button("Скопировать · весь маршрут")["copy_text"]["text"]
    assert command == f"/trip@AviaTestBot {token}"
    await tg.group(command, thread=0)
    assert "message_thread_id" not in tg.body
    await tg.hit("Отмена", thread=0)
    assert tg.bot.subs.count_active(CHAT) == 0
    await tg.group(command, thread=0)
    assert "устарела" in tg.body["text"]
    await tg.press(data="share:" + tg.bot.store.get(11).result_id)
    await tg.group(tg.button("Скопировать")["copy_text"]["text"], thread=0)
    await tg.hit("Опубликовать", thread=0)
    (trip,) = tg.bot.cloud.groups.store.list_active(CHAT, 0)
    assert not trip.sub.flight_filter and trip.offer.price == NIGHT.price


async def test_purchase_toggle_and_cross_chat_rejection(tg):
    trip = await tg.publish()
    store = tg.bot.cloud.groups.store
    buy = tg.button("Я купил")["callback_data"]
    for kw in ({"thread": 1}, {"chat": -77}):
        await tg.hit(data=buy, user=22, **kw)
        assert not store.get(trip.sub.id).buyers
    await tg.hit(data=buy, user=22)
    assert store.get(trip.sub.id).buyers == {22: "<Участник 22>"}
    assert "&lt;Участник 22&gt;" in tg.body["text"] and tg.body["message_id"] == trip.message_id
    await tg.hit(data=buy, user=31)
    assert "Все пассажиры" in tg.responses[-1]
    await tg.hit(data=buy, user=22)
    assert not store.get(trip.sub.id).buyers


async def test_rights_settings_budget_and_stop(tg):
    trip = await tg.publish()
    sid = trip.sub.id
    original = tg.body
    await tg.hit("Настройки", user=22)
    assert "администраторы" in tg.responses[-1] and tg.body is original
    await tg.hit("Настройки", user=31)
    assert tg.method == "sendMessage" and tg.body["message_id"] != trip.message_id
    menu_mid = tg.body["message_id"]
    await tg.hit("Задать бюджет", user=31)
    for digit in "7000":
        await tg.hit(digit, user=31)
    await tg.hit("Сохранить бюджет", user=31)
    assert tg.bot.subs.get(sid).threshold == 7000
    await tg.hit("Только при входе", user=31)
    assert tg.bot.subs.get(sid).notification_mode == "budget"
    await tg.hit("Изменить бюджет")
    await tg.hit("Убрать бюджет")
    assert tg.bot.subs.get(sid).threshold is None
    assert tg.bot.subs.get(sid).notification_mode == "drop"
    assert tg.body["message_id"] == menu_mid
    await tg.hit("Фильтры")
    await tg.hit("Багаж")
    await tg.hit("С багажом")
    await tg.hit("Сохранить фильтры")
    assert tg.bot.subs.get(sid).baggage_mode == "with" and not tg.bot.subs.price_series(sid, 0)
    await tg.hit("Остановить")
    await tg.hit("Да, остановить", user=22)
    assert tg.bot.subs.get(sid).active
    tg.admins.clear()
    await tg.hit("Да, остановить", user=31)
    assert tg.bot.subs.get(sid).active
    await tg.hit("Да, остановить", user=11)
    assert not tg.bot.subs.get(sid).active


async def test_refresh_throttle_and_removal(tg, monkeypatch):
    trip = await tg.publish()
    sid = trip.sub.id
    data = tg.button("Проверить цену")["callback_data"]
    await tg.hit(data=data)
    assert "5 минут" in tg.responses[-1]
    tg.bot.subs.mark_checked(sid, time.time() - 600)
    queries = []

    async def refresh(q):
        queries.append(q)
        await asyncio.sleep(0)
        return results(replace(MORNING, price=8000))

    monkeypatch.setattr(tg.bot, "_scheduler_search", refresh)
    await asyncio.gather(tg.hit(data=data, user=22), tg.hit(data=data, user=31))
    assert queries == [TRIP] and tg.bot.subs.last_price(sid)[0] == 8000
    await tg.hit(data=data)
    assert queries == [TRIP]
    assert tg.bot.users.get(22) is None and tg.bot.users.get(31) is None
    await tg.group(extra={"left_chat_member": {"id": 99, "is_bot": True}})
    assert not tg.bot.subs.get(sid).active


async def test_join_disabled_and_old_or_foreign_private_ticket(tg):
    tg.can_join = False
    await tg.say("LED MRV 21.01")
    snap = tg.bot.store.get(11)
    data = f"share:{snap.result_id}:{compute_offer_id(MORNING)}"
    await tg.press(data=data, user=22)
    assert "устарел" in tg.responses[-1]
    await tg.press(data=data)
    assert "запрещено" in tg.responses[-1]
    assert not tg.bot.cloud.groups.invites.items
    tg.can_join = True
    await tg.press(data=data)
    assert tg.button("Вылет")["url"]


async def test_text_ticket_and_blocked_users(tg):
    tg.bot.s.cloud_cards = False
    await tg.say("LED MRV 21.01")
    snap = tg.bot.store.get(11)
    await tg.press(data=f"ticket:{snap.result_id}:{compute_offer_id(MORNING)}")
    await tg.press("Отслеживать в беседе")
    assert tg.button("Вылет")["url"]
    tg.bot.users.register(22)
    tg.bot.users.set_blocked(22, True)
    n = len(tg.sent)
    await tg.group("/trips@AviaTestBot", user=22)
    await tg.hit(data="grp:list", user=22)
    assert len(tg.sent) == n


async def test_navigation_to_single_live_card_and_stale_alert(tg):
    trip = await tg.publish()
    await tg.hit("Все поездки")
    await tg.hit("СПб")
    assert tg.body["reply_parameters"]["message_id"] == trip.message_id
    assert "Я купил" not in str(tg.body)
    await tg.hit(data=f"grp:ticket:{trip.sub.id}:{compute_offer_id(NIGHT)}")
    assert "предложение изменилось" in tg.responses[-1]
    await tg.hit(data=f"grp:ticket:{trip.sub.id}:{compute_offer_id(MORNING)}")
    assert tg.button("К билету")["url"] == MORNING.url
    await tg.group(extra={"migrate_to_chat_id": -1000000034789})
    await tg.group("/trips@AviaTestBot", chat=-1000000034789)
    await tg.hit("СПб", chat=-1000000034789)
    mid = tg.body["message_id"]
    await tg.group("/trips@AviaTestBot", chat=-1000000034789)
    assert tg.button("СПб")["url"] == f"https://t.me/c/34789/28/{mid}"


async def test_manual_search_failure_sends_short_notice_and_keeps_old_price(tg, monkeypatch):
    trip = await tg.publish()
    tg.bot.subs.mark_checked(trip.sub.id, time.time() - 600)

    async def unavailable(_):
        raise TimeoutError

    monkeypatch.setattr(tg.bot, "_scheduler_search", unavailable)
    await tg.hit("Проверить цену")
    assert "Не удалось подтвердить цену" in tg.body["text"]
    assert tg.body["message_thread_id"] == trip.thread_id
    assert tg.bot.cloud.groups.store.get(trip.sub.id).offer == trip.offer


async def test_expired_invite_and_concurrent_confirmation(tg):
    token = await tg.share()
    invite = tg.bot.cloud.groups.invites.items[token.removeprefix("trip_")]
    invite.expires = time.monotonic() - 1
    await tg.group("/start@AviaTestBot " + token)
    assert "устарела" in tg.body["text"]
    token = await tg.share()
    await tg.group("/start@AviaTestBot " + token)
    publish = tg.button("Опубликовать")["callback_data"]
    await asyncio.gather(tg.hit(data=publish), tg.hit(data=publish))
    assert tg.bot.subs.count_active(CHAT) == 1
