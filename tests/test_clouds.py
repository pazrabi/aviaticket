"""Пользовательские шаги «За облаками», включая настоящий multipart через подставной Bot API."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from io import BytesIO

import httpx
import pytest
import pytest_asyncio
from PIL import Image, ImageDraw

from avia.bot import Bot
from avia.chat_state import decode_snapshot, encode_snapshot
from avia.clouds import art
from avia.clouds.canvas import cover
from avia.clouds.content import Change, arrival_date, clock, flight_scene, stops
from avia.clouds.messages import Journey, board_page
from avia.clouds.preferences import View, find_zone, sky
from avia.clouds.tracking import Notice, flight_filter
from avia.config import Settings
from avia.history import PriceHistory
from avia.models import Leg, Offer, Query, SiteResult
from avia.offers import assign_ids
from avia.parsing import parse_query
from avia.scheduler import Scheduler
from avia.store import ResultStore

DAY = date(2027, 1, 21)
TRIP = Query("LED", "MRV", DAY)
NIGHT = Offer(
    "aviasales",
    7140,
    airline="Победа",
    depart_time="23:10",
    arrive_time="07:45",
    duration="8ч 35м",
    transfers=1,
    baggage="без багажа",
    layovers=["Москва, 3 ч 10 мин"],
    depart_at="2027-01-21T23:10",
    arrive_at="2027-01-22T07:45",
    flight_numbers=["DP 1", "DP 2"],
    layover_times=[["2027-01-22T00:45", "2027-01-22T03:55"]],
    url="https://example.org/flights",
)
MORNING = Offer(
    "kupibilet",
    8400,
    airline="Россия",
    depart_time="07:40",
    arrive_time="11:35",
    duration="3ч 55м",
    transfers=0,
    baggage="с багажом",
    flight_numbers=["FV 1"],
    url="https://example.org/buy",
    url_is_direct=True,
)
EVENING = replace(MORNING, price=8880, depart_time="18:10", arrive_time="22:15", duration="4ч 5м")
DAYTIME = replace(MORNING, price=9620, depart_time="15:20", arrive_time="19:25", duration="4ч 5м")


def results(*offers):
    return [
        SiteResult(site, True, [replace(x) for x in offers if x.site == site])
        for site in dict.fromkeys(o.site for o in offers)
    ]


def check_image(raw):
    assert len(raw) < 1_000_000
    with Image.open(BytesIO(raw)) as im:
        assert im.format == "JPEG" and im.width in (1350, 1440)
        assert im.width + im.height <= 10000 and 0.05 < im.width / im.height < 20
        im.verify()


class Telegram:
    def __init__(self):
        self.sent = []
        self.answers = 0
        self.failures = []
        self.next_id = 100

    def request(self, req):
        method = req.url.path.split("/")[-1]
        assert req.url.host == "api.telegram.org"
        if method == "answerCallbackQuery":
            self.answers += 1
            return httpx.Response(200, json={"ok": True, "result": True})
        if "multipart/" in req.headers["content-type"]:
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + req.headers["content-type"].encode() + b"\r\n\r\n" + req.content
            )
            body = {
                p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                for p in message.iter_parts()
            }
            assert isinstance(body.get("photo"), bytes)
            check_image(body["photo"])
            body = {k: (v if k == "photo" else v.decode()) for k, v in body.items()}
            for k in ("media", "reply_markup", "chat_id", "message_id"):
                if k in body:
                    body[k] = json.loads(body[k])
            if method == "editMessageMedia":
                assert body["media"]["type"] == "photo"
                assert body["media"]["media"] == "attach://photo"
        else:
            body = json.loads(req.content)
        if method in ("sendPhoto", "editMessageMedia") and self.failures:
            data = self.failures.pop(0)
            return httpx.Response(data["error_code"], json={"ok": False, **data})
        if method.startswith("send"):
            self.next_id += 1
        body.setdefault("message_id", self.next_id)
        if body.get("reply_markup"):
            for row in body["reply_markup"]["inline_keyboard"]:
                for b in row:
                    assert b.get("style", "primary") in {"primary", "success", "danger"}
                    assert len(b.get("callback_data", "").encode()) <= 64
                    assert sum(k in b for k in ("callback_data", "url", "copy_text")) == 1
        self.sent.append((method, body))
        res = {"message_id": body["message_id"]}
        if method in ("sendPhoto", "editMessageMedia"):
            res["photo"] = [{"file_id": "cached-photo"}]
        return httpx.Response(200, json={"ok": True, "result": res})

    @property
    def body(self):
        return self.sent[-1][1]

    @property
    def method(self):
        return self.sent[-1][0]

    @property
    def buttons(self):
        return [b for row in self.body["reply_markup"]["inline_keyboard"] for b in row]

    def button(self, label):
        return next(b for b in self.buttons if label in b["text"])

    async def press(self, label=None, *, data=None, user=11):
        old = self.answers
        mid = self.body["message_id"]
        msg = {"chat": {"id": user, "type": "private"}, "message_id": mid}
        if self.method in ("editMessageMedia", "sendPhoto"):
            msg["photo"] = [{"file_id": "photo"}]
        await self.bot.handle_callback(
            {"from": {"id": user}, "message": msg, "id": "q", "data": data or self.button(label)["callback_data"]}
        )
        assert self.answers == old + 1

    async def say(self, text, user=11):
        await self.bot.handle({"chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text})


@pytest_asyncio.fixture
async def tg(tmp_path, monkeypatch):
    s = Settings(sites=[], tg_token="dummy", tg_allowed_ids={11}, tg_open=True, storage_dir=tmp_path)
    api = Telegram()
    bot = Bot(s)
    await bot.http.aclose()
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(api.request))
    bot.dialog.today = lambda: date(2027, 1, 12)
    api.bot = bot
    api.offers = [NIGHT, MORNING, EVENING, DAYTIME, replace(NIGHT, price=7400, site="tutu")]
    api.searches = []

    async def fake_search(q, s, **kwargs):
        api.searches.append(q)
        return results(*api.offers)

    monkeypatch.setattr("avia.bot.search", fake_search)
    try:
        yield api
    finally:
        await bot.http.aclose()


@pytest.mark.asyncio
async def test_real_chat_search_photo_edit_ticket_via_sellers_and_back(tg):
    await tg.say("/start")
    assert tg.method == "sendPhoto" and tg.body["photo"] == cover("sunset")
    assert tg.button("Найти билеты")["style"] == "success"
    await tg.say("/start")
    assert tg.body["photo"] == "cached-photo"
    await tg.say("Петербург Минводы 21.01")
    snap = tg.bot.store.get(11)
    assert snap.query == TRIP and len(snap.flat) == 4
    assert tg.method == "editMessageMedia"
    mid = tg.body["message_id"]
    assert tg.body["media"].get("caption", "") == ""
    assert {clock(o) for o in snap.flat} == {b["text"] for b in tg.buttons[:4]}
    await tg.press("23:10")
    assert tg.method == "editMessageMedia" and tg.body["message_id"] == mid
    assert tg.button("Рейсы")["url"] == NIGHT.url
    await tg.press("Пересадка")
    assert tg.method == "editMessageMedia" and tg.body["message_id"] == mid
    await tg.press("К билету")
    await tg.press("Подробнее")
    assert tg.method == "sendMessage" and "Победа" in tg.body["text"]
    assert "22 янв" in tg.body["text"]
    assert "23:10" in tg.button("Скопировать")["copy_text"]["text"]
    await tg.press("Сравнить продавцов")
    assert [b["url"] for b in tg.buttons if "url" in b] == [NIGHT.url, NIGHT.url]
    await tg.press("К билету")
    await tg.press("К табло")
    await tg.press("07:40")
    assert tg.button("К билету")["url"] == MORNING.url
    await tg.press("К табло")
    await tg.press("Ещё")
    await tg.press("Показать текстом")
    assert "23:10" in tg.body["text"] and "07:45+1" in tg.body["text"]
    assert "Через Москву · без багажа · Победа · 8 ч 35 мин" in tg.body["text"]
    await tg.press("К табло")
    assert tg.method == "editMessageMedia"


@pytest.mark.asyncio
async def test_local_sky_view_persistence_and_independent_ticket(tg):
    await tg.say("/sky")
    await tg.press("По времени")
    await tg.press("Ещё ›")
    await tg.press("Иркутск")
    assert (await tg.bot.cloud.prefs(11)).zone == "Asia/Irkutsk"
    await tg.say("/zone Pacific/Auckland")
    assert "Pacific/Auckland" in tg.body["caption"]
    await tg.say("/zone ../../secret")
    assert "Не нашёл" in tg.body["text"]
    assert (await tg.bot.cloud.prefs(11)).zone == "Pacific/Auckland"
    assert (await tg.bot.cloud.prefs(12)) == View()
    await tg.say("/view")
    await tg.press("Текст")
    await tg.press("Какие поля?")
    await tg.press("Прилёт")
    await tg.press("Назад")
    await tg.press("Оформление")
    await tg.press("Табло и билеты")
    await tg.press("Обложка")
    await tg.press("Готово")
    v = View.load(tg.bot.users.display_settings(11))
    assert v.arrival and not v.images and not v.cards and not v.cover and v.zone == "Pacific/Auckland"
    await tg.say("/start")
    assert tg.method == "sendMessage"
    await tg.say("LED MRV 21.01")
    assert tg.method == "editMessageText"
    await tg.press("23:10")
    assert "Победа" in tg.body["text"]
    await tg.say("/view")
    await tg.press("Картинка")
    await tg.press("Отмена")
    assert await tg.bot.cloud.prefs(11) == v


@pytest.mark.asyncio
async def test_photo_retries_fallback_and_missing_assets(tg, monkeypatch):
    tg.failures.append({"error_code": 429, "parameters": {"retry_after": 2}})
    slept = []

    async def later(seconds):
        slept.append(seconds)

    tg.bot._sleep = later
    await tg.say("/start")
    assert tg.method == "sendPhoto" and slept == [2]
    tg.failures.append({"error_code": 400, "description": "invalid file id"})
    await tg.say("/start")
    assert isinstance(tg.body["photo"], bytes)
    tg.failures.append({"error_code": 400, "description": "MEDIA_EMPTY"})
    await tg.say("LED MRV 21.01")
    assert tg.method == "editMessageText" and "23:10" in tg.body["text"]

    def broken(*args):
        raise OSError("no font")

    monkeypatch.setattr(art, "ticket", broken)
    await tg.press("23:10")
    assert tg.method == "editMessageText" and "Победа" in tg.body["text"]
    assert tg.button("Рейсы")["url"] == NIGHT.url
    tg.bot.s.cloud_cards = False
    await tg.say("/start")
    assert tg.method == "sendMessage" and "Куда летим?" in tg.body["text"]


@pytest.mark.asyncio
async def test_new_cheapest_offer_vs_same_departure_and_old_buttons(tg):
    tg.offers = [MORNING, replace(NIGHT, price=8970)]
    await tg.say("LED MRV 21.01")
    await tg.press("07:40")
    await tg.press("Следить")
    pin_button = tg.button("Только вылет")["callback_data"]
    whole_button = tg.button("Весь маршрут")["callback_data"]
    await tg.press(data=pin_button)
    await tg.press(data=whole_button)
    await tg.press(data=whole_button)
    store = tg.bot.subs
    pinned, whole = store.list_active(11)
    assert pinned.flight_filter == flight_filter(MORNING)
    assert whole.flight_filter == "" and store.first_price(whole.id) == 8400
    assert Notice.load(TRIP, store.card(whole.id)).event.current.url is None
    assert store.deactivate(pinned.id, 11)
    assert store.restore(pinned.id, 11, DAY, 3)
    now = [datetime(2027, 1, 13, tzinfo=timezone.utc).timestamp()]
    attempts = []

    async def lookup(q):
        assert q == TRIP
        attempts.append(q)
        return results(*tg.offers)

    async def old_notify(*a):
        pytest.fail("Со структурированной доставкой не отправляем второе уведомление")

    scheduler = Scheduler(
        store, lookup, old_notify, notify_card=tg.bot.cloud.notify, clock=lambda: now[0], today=tg.bot.dialog.today
    )
    tg.offers = [NIGHT, MORNING]
    # Сменился минимум по маршруту, но цена выбранного утреннего вылета прежняя.
    assert await scheduler.run_once() == 1
    assert len(attempts) == 1
    assert store.get(pinned.id).last_notified_price is None
    assert store.get(whole.id).last_notified_price == 7140
    notice = Notice.load(TRIP, store.card(whole.id))
    assert notice.event.changed and notice.event.before == 8400 and notice.event.former.price == 8400
    assert notice.event.difference().replace("\xa0", " ") == "−1 260 ₽"
    assert notice.event.summary() == "На 4 ч 40 мин дольше · прилёт 22 янв"
    assert tg.method == "sendPhoto" and len(tg.buttons) == 1
    compare = tg.button("Что изменилось?")["callback_data"]
    await tg.press(data=compare)
    await tg.press("Прежний")
    assert tg.button("К билету")["url"] == MORNING.url
    await tg.press("К сравнению")
    await tg.press("Билет ·")
    assert tg.button("Рейсы")["url"] == NIGHT.url
    await tg.press("К уведомлению")
    assert tg.button("Что изменилось?")["callback_data"] == compare
    assert tg.bot.store.get(11).flat[0].price == MORNING.price
    await tg.press(data=compare, user=12)
    assert "не найдена" in tg.body["text"]
    assert NIGHT.url not in str(tg.body)

    # Прежнего рейса нет в выдаче. Его подписке не подставляется ночной.
    now[0] += 15000
    tg.offers = [replace(NIGHT, price=6200)]
    assert await scheduler.run_once() == 1
    assert store.last_price(pinned.id)[0] == 8400
    assert tg.button("К билету")
    await tg.press(data=compare)
    assert "устарело" in tg.body["text"]
    # Снизилась и цена утреннего рейса. В карточке именно он.
    now[0] += 15000
    tg.offers += [replace(MORNING, price=6980)]
    assert await scheduler.run_once() == 1
    assert store.get(pinned.id).last_notified_price == 6980
    assert Notice.load(TRIP, store.card(pinned.id)).event.current.depart_time == "07:40"
    # Ошибка доставки не сдвигает опорную цену.
    now[0] += 15000
    tg.failures.append({"error_code": 403, "description": "blocked"})
    tg.offers = [replace(NIGHT, price=5000)]
    assert await scheduler.run_once() == 0
    assert store.get(whole.id).last_notified_price == 6200
    assert Notice.load(TRIP, store.card(whole.id)).event.current.price == 6200


@pytest.mark.asyncio
async def test_comparison_in_live_results_and_old_result_does_not_open_new_trip(tg):
    tg.offers = [MORNING]
    await tg.say("LED MRV 21.01")
    old = tg.button("07:40")["callback_data"]
    tg.offers = [replace(MORNING, price=8460), NIGHT]
    await tg.say("LED MRV 21.01")
    await tg.press("23:10")
    await tg.press("Что изменилось?")
    assert "8 460" in tg.button("Прежний")["text"].replace("\xa0", " ")
    await tg.press("За чем следить?")
    assert "07:40" in tg.button("Только вылет")["text"]
    await tg.press(data=old)
    assert "устарели" in tg.body["text"]
    assert not tg.bot.subs.list_active(11)


def test_only_previous_comparable_search_used_even_after_restart(tmp_path):
    store = ResultStore()

    def put(sid, o):
        return store.put(11, TRIP, results(o), "any", [o], pool=[o], view="compact", result_id=sid)

    put("before", MORNING)
    put("current", EVENING)
    now = decode_snapshot(encode_snapshot(put("current", NIGHT)))
    assert now.previous_best.price == MORNING.price
    assert now.flat[0].layover_times == NIGHT.layover_times
    assert Journey.search(now, now.flat[0]).event.changed
    fresh = store.put(11, replace(TRIP, adults=2), [], "any", [NIGHT], pool=[NIGHT], result_id="two")
    assert fresh.previous_best is None
    history = PriceHistory(tmp_path / "scoped.sqlite")

    def record(q, *items):
        batch = assign_ids(results(*items))
        history.annotate(q, batch)
        return batch[0].offers

    initial, duplicate = record(TRIP, NIGHT, replace(NIGHT, price=7400))
    assert initial.prev_price is None and duplicate.prev_price is None
    for q in (
        replace(TRIP, adults=2),
        replace(TRIP, depart=DAY + timedelta(days=1)),
        replace(TRIP, destination="IST"),
        replace(TRIP, return_date=DAY + timedelta(days=7)),
    ):
        assert record(q, NIGHT)[0].prev_price is None
    assert record(TRIP, replace(NIGHT, baggage="с багажом"))[0].prev_price is None
    assert record(TRIP, NIGHT)[0].prev_price in (7140, 7400)


def test_zones_boundary_hours_and_mode_privacy():
    assert [sky(n) for n in (0, 4, 5, 10, 11, 16, 17, 20, 21, 23)] == [
        "night",
        "night",
        "dawn",
        "dawn",
        "day",
        "day",
        "dusk",
        "dusk",
        "night",
        "night",
    ]
    utc = datetime(2026, 12, 21, 14, tzinfo=timezone.utc)
    assert View().scene(utc) == "sunset"
    assert View(zone="Europe/Moscow").scene(utc) == "dusk"
    assert View(zone="Asia/Irkutsk").scene(utc) == "night"
    assert View(zone="Europe/Berlin").scene(utc) == "day"
    assert View(zone="Europe/Berlin").scene(utc.replace(month=7, hour=15)) == "dusk"
    assert find_zone("спб") == "Europe/Moscow"
    assert find_zone("../../etc/passwd") is None
    for mode in ("dawn", "day", "dusk", "night", "sunset"):
        check_image(cover(mode))
    assert len({cover(k) for k in ("dawn", "day", "dusk", "night", "sunset")}) == 5
    assert flight_scene(NIGHT) == "night"
    assert flight_scene(replace(NIGHT, depart_time=None)) == "night"
    assert flight_scene(Offer("x", 1)) == "sunset"
    assert arrival_date(replace(NIGHT, arrive_at=None), DAY) is None
    assert parse_query("Петербург Минводы 21.01", today=DAY) == TRIP


def test_alert_visibility_cannot_hide_change_of_day_or_removed_baggage():
    e = Change(TRIP, NIGHT, MORNING.price, MORNING)
    v = View().preset("short")
    assert v.unpacked(v.packed()) == v
    assert e.lines(v) == ["21 янв", "Теперь через Москву", "Прилёт 22 янв · без багажа"]
    assert all(x in "\n".join(e.lines(v.preset("full"))) for x in ("23:10", "07:45", "Победа", "Было от"))
    assert e.difference("pct") == "−15%" and e.difference("off") == ""
    assert View.load('{"zone":"no","cards":"false","delta":3}') == View()
    assert View.load("{bad") == View()
    assert View.load(v.dumps()) == v
    assert Notice.load(TRIP, "broken") is None
    assert not stops(replace(NIGHT, layover_times=None))[0].arrival
    assert "22 янв" in stops(NIGHT)[0].formatted()


def test_board_airlines_fit_beside_duration_and_wrap_with_baggage(monkeypatch):
    # Проверяем строки после подгонки шрифта и обрезки, на входе в Pillow.
    rendered = {}
    draw_text = ImageDraw.ImageDraw.text

    def record(draw, xy, text, *args, **kwargs):
        rendered[text] = draw.textbbox(xy, text, font=kwargs["font"], anchor=kwargs["anchor"])
        return draw_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    direct = replace(MORNING, baggage="без багажа", airline="Уральские  авиалинии")
    connection = replace(NIGHT, layovers=["Екатеринбург, 3 ч"], airline="Uzbekistan Airways")
    unknown = replace(DAYTIME, airline=None)
    raw = art.board(TRIP, [direct, connection, unknown], "sunset")
    check_image(raw)
    with Image.open(BytesIO(raw)) as im:
        assert im.width == 1440
    line = rendered["Прямой · без багажа · Уральские авиалинии"]
    duration = rendered["3 ч 55 мин"]
    assert line[2] < duration[0]
    assert rendered["Пересадка · Екатеринбург"][3] < rendered["Без багажа · Uzbekistan Airways"][1]
    assert rendered["Без багажа · Uzbekistan Airways"][3] < rendered["Прямой · с багажом"][1]


def test_board_text_escapes_airline_and_skips_missing_names():
    offers = [replace(MORNING, airline=name) for name in ("Air & Air", "   ", "12345")]
    snap = ResultStore().put(11, TRIP, [], "any", offers, pool=offers, result_id="names", view="compact")
    page = board_page(snap, View(), section="text")
    assert "Прямой · с багажом · Air &amp; Air · 3 ч 55 мин" in page.text
    assert page.text.count("Прямой · с багажом · 3 ч 55 мин") == 2


def test_art_for_returns_repeated_times_partial_and_long_values():
    q = replace(TRIP, return_date=DAY + timedelta(days=6), adults=2)
    back = Leg(airline="Россия", depart_time="14:50", arrive_time="18:05", duration="3ч 15м", transfers=0)
    a = replace(NIGHT, back=back, price=100180, carry_on="Ручная кладь " + "1" * 500, baggage=None)
    b = replace(MORNING, price=99500, depart_time="23:10", back=back)
    more = replace(a, back=replace(back, transfers=None), price=80000)
    snap = ResultStore().put(11, q, [], "any", [a, b], pool=[a, b], result_id="return", view="compact")
    page = board_page(snap, View())
    assert len({x["text"] for x in page.rows[0]}) == 2
    assert "за двоих" in page.text and "Обратно" in page.text and "багаж не указан" in page.text
    assert "багаж не указан · Победа" in page.text
    assert "Обратно 14:50 → 18:05 · прямой · Россия" in page.text
    for image in (
        page.render(),
        art.ticket(q, a),
        art.ticket(q, more),
        art.comparison(Change(q, a, b.price, b)),
        art.alert(Change(q, a, b.price, b), View().preset("full")),
    ):
        check_image(image)
    assert flight_filter(a) != flight_filter(replace(a, back=replace(back, depart_time="15:15")))
    assert not flight_filter(replace(a, arrive_time=None, arrive_at=None))
    assert not flight_filter(replace(a, airline=None, flight_numbers=None))


@pytest.mark.asyncio
@pytest.mark.parametrize("open_ticket", [True, False])
async def test_last_site_does_not_replace_open_ticket(tg, monkeypatch, open_ticket):
    from avia.config import SiteConfig

    tg.bot.s.card_early = True
    tg.bot.s.card_early_sites = 1
    tg.bot.s.sites = [SiteConfig(o.site, "https://example.org") for o in (MORNING, NIGHT)]
    seen, resume = asyncio.Event(), asyncio.Event()
    real_send = tg.bot._send_early_card

    async def early(*args, **kwargs):
        card = await real_send(*args, **kwargs)
        seen.set()
        return card

    async def staged(q, s, *, on_site_done=None, **kw):
        first, last = results(MORNING, NIGHT)
        await on_site_done(first)
        await resume.wait()
        await on_site_done(last)
        return [first, last]

    monkeypatch.setattr(tg.bot, "_send_early_card", early)
    monkeypatch.setattr("avia.bot.search", staged)
    task = asyncio.create_task(tg.say("Петербург Минводы 21.01"))
    try:
        await asyncio.wait_for(seen.wait(), 4)
        mid = tg.body["message_id"]
        assert tg.method == "sendPhoto" and "поиск продолжается" in tg.body["caption"]
        if open_ticket:
            await tg.press("07:40")
            assert tg.method == "editMessageMedia" and tg.button("Подробнее")
        index = len(tg.sent)
    finally:
        resume.set()
        await task
    new = [(method, body) for method, body in tg.sent[index:] if method in {"sendPhoto", "editMessageMedia"}]
    assert len(new) == 1
    method, final = new[0]
    assert method == ("sendPhoto" if open_ticket else "editMessageMedia")
    assert (final["message_id"] != mid) == open_ticket
    assert "23:10" in [b["text"] for r in final["reply_markup"]["inline_keyboard"] for b in r]
    assert not tg.bot._early_boards


@pytest.mark.asyncio
@pytest.mark.parametrize("during_final", [False, True])
async def test_cheaper_board_ticket_survives_late_price_and_final_render(tg, monkeypatch, during_final):
    from avia.config import SiteConfig

    tg.bot.s.card_early = True
    tg.bot.s.card_early_sites = 1
    rows = results(MORNING, NIGHT, replace(EVENING, site="tutu", price=6800), replace(DAYTIME, site="ttravel"))
    tg.bot.s.sites = [SiteConfig(r.site, "https://example.org") for r in rows]
    sent, improved, resume, rendering = (asyncio.Event() for _ in range(4))
    real_send = tg.bot._send_early_card
    real_update = tg.bot._edit_early_price
    real_screen = tg.bot.cloud.board_screen

    async def early(*args, **kwargs):
        card = await real_send(*args, **kwargs)
        sent.set()
        return card

    async def update(*args, **kwargs):
        ok = await real_update(*args, **kwargs)
        improved.set()
        return ok

    async def screen(*args, **kwargs):
        if during_final and not kwargs["pending"] and not rendering.is_set():
            rendering.set()
            await asyncio.Event().wait()  # открытие билета должно отменить эту правку
        return await real_screen(*args, **kwargs)

    async def staged(q, s, *, on_site_done, **kwargs):
        await on_site_done(rows[0])
        await sent.wait()
        await on_site_done(rows[1])
        await resume.wait()
        for r in rows[2:]:
            await on_site_done(r)
        return rows

    monkeypatch.setattr(tg.bot, "_send_early_card", early)
    monkeypatch.setattr(tg.bot, "_edit_early_price", update)
    monkeypatch.setattr(tg.bot.cloud, "board_screen", screen)
    monkeypatch.setattr("avia.bot.search", staged)
    task = asyncio.create_task(tg.say("Петербург Минводы 21.01"))
    try:
        await asyncio.wait_for(improved.wait(), 4)
        mid = next(body["message_id"] for method, body in tg.sent if method == "sendPhoto")
        assert tg.method == "editMessageMedia" and tg.body["message_id"] == mid
        assert "поиск продолжается" in tg.body["media"]["caption"]
        ticket = tg.button("23:10")["callback_data"]
        if during_final:
            resume.set()
            await asyncio.wait_for(rendering.wait(), 4)
        index = len(tg.sent)
        msg = {"chat": {"id": 11, "type": "private"}, "message_id": mid, "photo": [{"file_id": "photo"}]}
        await tg.bot.handle_callback({"from": {"id": 11}, "message": msg, "id": "q", "data": ticket})
    finally:
        resume.set()
        await asyncio.wait_for(task, 5)
    photos = [(m, b) for m, b in tg.sent[index:] if m in {"sendPhoto", "editMessageMedia"}]
    assert len(photos) == 2
    opened = next(body for method, body in photos if method == "editMessageMedia")
    assert opened["message_id"] == mid
    assert any("Подробнее" in b["text"] for r in opened["reply_markup"]["inline_keyboard"] for b in r)
    final = next(body for method, body in photos if method == "sendPhoto")
    assert final["message_id"] != mid
    assert any("18:10" in b["text"] for r in final["reply_markup"]["inline_keyboard"] for b in r)
    assert not tg.bot._early_boards


@pytest.mark.asyncio
async def test_private_chat_only_for_everyone(tg):
    chat = {"type": "supergroup", "id": -11}
    for uid in (11, 12):
        msg = {"chat": chat, "from": {"id": uid}, "text": "/start"}
        await tg.bot.handle(msg)
        await tg.bot.handle_callback({"message": msg, "from": msg["from"], "data": "view:open", "id": "q"})
    assert not tg.sent
    assert tg.bot.users.get(12) is None


@pytest.mark.asyncio
async def test_compact_home_and_preview_other_real_offers(tg):
    await tg.say("/start")
    assert len(tg.buttons) == 5
    assert all(tg.button(label) for label in ("Найти билеты", "История поиска", "Отслеживания", "Настройки", "Помощь"))
    await tg.press("Помощь")
    assert tg.button("Настройки")
    assert not any(label in b["text"] for b in tg.buttons for label in ("Фон", "Небо", "Вид сообщений"))
    await tg.press("Настройки")
    assert tg.button("Фон") and tg.button("Вид сообщений")
    await tg.press("Вид сообщений")
    assert "После поиска" in tg.body["text"]
    assert not any("Другой пример" in b["text"] for b in tg.buttons)
    await tg.say("LED MRV 21.01")
    snap = tg.bot.store.get(11)
    await tg.say("/view")
    first = tg.body["photo"]
    await tg.press("Другой пример")
    assert tg.method == "editMessageMedia" and tg.body["photo"] != first
    await tg.press("Текст")
    assert clock(snap.flat[1]) in tg.body["text"]
    await tg.press("Подробно")
    assert clock(snap.flat[1], arrival=True) in tg.body["text"]
    await tg.press("Готово")
    assert tg.button("К настройкам")["callback_data"] == "settings:open"
    prefs = await tg.bot.cloud.prefs(11)
    assert not prefs.cards and prefs.images and prefs.previous
    assert not tg.bot.subs.list_active(11) and tg.bot.store.get(11) is snap
    await tg.say("/settings")
    assert "Настройки" in tg.body["text"] and tg.button("Вид сообщений") and tg.button("Фон")


@pytest.mark.asyncio
async def test_edit_one_filter_from_empty_results_without_immediate_search(tg):
    tg.offers = [MORNING]
    await tg.say("LED MRV 21.01 2")
    for label in ("Условия", "Багаж", "С багажом", "Фильтры", "Пересадки", "Только прямые",
                  "Время вылета", "вечер", "Назад", "Готово", "Найти билеты"):
        await tg.press(label)
    assert "нет подходящих" in tg.body["text"]
    assert tg.button("Показать с пересадками")
    empty = tg.bot.store.get(11)
    assert not empty.pool
    await tg.press("Изменить фильтры")
    assert "вечером" in tg.body["text"] and "с багажом" in tg.body["text"]
    await tg.press("Сбросить всё")
    await tg.press("К результатам")
    assert "вечером" in tg.body["text"] and "только прямые" in tg.body["text"]
    for label in ("Изменить фильтры", "Время вылета", "Не важно", "Назад", "Готово"):
        await tg.press(label)
    assert len(tg.searches) == 2
    assert "вечером" not in tg.body["text"] and "только прямые" in tg.body["text"]
    assert "с багажом" in tg.body["text"] and tg.button("Пассажиры · 2")
    assert tg.bot.subs.recent_searches(11)[0].criteria == empty.criteria
    await tg.press("Найти билеты")
    assert tg.button("07:40") and tg.searches == [replace(TRIP, adults=2)] * 3
    updated = tg.bot.store.get(11)
    assert updated.baggage_mode == "with" and updated.criteria == replace(empty.criteria, depart_parts=frozenset())


@pytest.mark.asyncio
async def test_search_history_opens_editable_confirmation_before_running_search(tg):
    await tg.say("LED MRV 21.01")
    await tg.say("/start")
    await tg.press("История поиска")
    assert "21 янв" in tg.button("Минводы")["text"]
    await tg.press("Минводы")
    assert "21 янв" in tg.body["text"] and tg.button("Изменить даты")
    assert tg.button("Найти билеты")["callback_data"].startswith("search:")
    for label in ("Пассажиры", "2", "Багаж", "С багажом", "Фильтры", "Пересадки", "Только прямые", "Готово"):
        await tg.press(label)
    assert tg.searches == [TRIP]
    await tg.press("Найти билеты")
    assert tg.searches == [TRIP, replace(TRIP, adults=2)]
    snap = tg.bot.store.get(11)
    assert snap.baggage_mode == "with" and snap.criteria.max_transfers == 0

    await tg.say("/history")
    await tg.press("Минводы")
    assert tg.button("Пассажиры · 2")
    assert "с багажом" in tg.body["text"] and "только прямые" in tg.body["text"]
    assert len(tg.searches) == 2


@pytest.mark.asyncio
async def test_search_history_is_private_and_clear_requires_confirmation(tg):
    await tg.say("LED MRV 21.01")
    await tg.say("/history")
    entry = tg.button("Минводы")["callback_data"]
    await tg.say("/history", user=12)
    assert "Минводы" not in str(tg.body)
    await tg.press(data=entry, user=12)
    assert "Петербург" not in str(tg.body)
    assert tg.bot.users.get(12).total_searches == 0

    await tg.say("/history")
    await tg.press("Очистить историю")
    assert tg.bot.subs.recent_searches(11)
    await tg.press("Да, очистить")
    assert not tg.bot.subs.recent_searches(11)
    await tg.say("/history")
    assert "Минводы" not in str(tg.body)
    await tg.press(data=entry)
    assert "Петербург" not in str(tg.body)
    assert tg.searches == [TRIP]


@pytest.mark.asyncio
async def test_custom_emoji_buttons_and_non_premium_fallback(tg):
    from avia.clouds.icons import PACK, custom_icons, dialog_label, icon_ids, icon_rejected

    default_icons = icon_ids("")
    assert len(default_icons) == 24 and len(set(default_icons.values())) == 24
    assert icon_ids("0") == {}
    icons = icon_ids("search=5432109876543210,bell=987,info=oops,choice=0,invalid=123,other")
    assert icons == {"🔎": "5432109876543210", "🔔": "987"}
    tg.bot._icon_ids = icons
    tg.failures.append({"error_code": 400, "description": "CUSTOM_EMOJI_INVALID"})
    await tg.say("/start")
    assert tg.method == "sendPhoto"
    assert tg.button("Найти билеты")["text"] == "🔎 Найти билеты"
    await tg.say("/start")
    button = tg.button("Найти билеты")
    assert button["icon_custom_emoji_id"] == icons["🔎"] and button["text"] == "Найти билеты"
    assert button["style"] == "success" and button["callback_data"] == "menu:go"
    assert tg.bot._icons_retry_at == 0.0

    # Отказ по правам (premium / 403) включает паузу и повторяет отправку с обычными значками.
    tg.failures.append({"error_code": 400, "description": "Bad Request: PREMIUM_ACCOUNT_REQUIRED"})
    sent_before = len(tg.sent)
    await tg.say("/start")
    assert len(tg.sent) == sent_before + 1
    assert tg.button("Найти билеты")["text"] == "🔎 Найти билеты"
    assert tg.bot._icons_retry_at > 0
    await tg.say("/start")
    assert all("icon_custom_emoji_id" not in x for x in tg.buttons)
    assert tg.button("Найти билеты")["text"] == "🔎 Найти билеты"

    # Несвязанная ошибка 400 не считается отказом от значков.
    assert not icon_rejected({"error_code": 400, "description": "Bad Request: message is not modified"})
    assert icon_rejected({"error_code": 400, "description": "BUTTON_ICON_INVALID"})
    assert icon_rejected({"error_code": 403, "description": "USER_PREMIUM_REQUIRED"})

    # Вспомогательные проверки маппинга и пропуска админских кнопок.
    admin_markup = {"inline_keyboard": [[{"text": "🔎 Проверка", "callback_data": "adm:check"}]]}
    assert custom_icons(admin_markup, icons) is admin_markup
    assert custom_icons({"inline_keyboard": [[{"text": "⏱ Время", "callback_data": "adv:1:s_dur"}]]}, default_icons)[
        "inline_keyboard"
    ][0][0]["icon_custom_emoji_id"] == PACK["clock"][1]
    assert dialog_label(View(icons=False), "adv:1:dp_night", "✅ 🌙 ночь") == "✓ ночь"
    assert dialog_label(View(icons=False), "adv:1:done", "✅ Готово") == "Готово"
    assert dialog_label(View(icons=True), "sky:open", "Небо") in {"☀️ Небо", "🌙 Небо"}
    assert dialog_label(View(icons=True), "trip:1:one", "Только туда") == "✈️ Только туда"
    assert dialog_label(View(icons=True), "trip:1:rt", "Туда и обратно") == "🔄 Туда и обратно"
    assert dialog_label(View(icons=True), "pax:1:menu", "Пассажиры") == "👤 Пассажиры"
    assert dialog_label(View(icons=True), "adv:1:menu", "Фильтры") == "🎛️ Фильтры"
    assert dialog_label(View(icons=True), "submode:1:drop", "Только падение") == "📉 Только падение"

    tg.bot.users.set_display_settings(11, View(icons=False).dumps())
    tg.bot._icons_retry_at = 0.0
    await tg.say("/start")
    assert all("icon_custom_emoji_id" not in x for x in tg.buttons)
    assert tg.button("Найти билеты")["text"] == "Найти билеты"


@pytest.mark.asyncio
async def test_custom_emoji_silent_strip_does_not_resend_and_backs_off(tg, monkeypatch):
    from avia.clouds.icons import icon_ids

    tg.bot._icon_ids = icon_ids("")
    calls = []

    def strip_request(req):
        method = req.url.path.split("/")[-1]
        calls.append(method)
        if "multipart/" in req.headers["content-type"]:
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + req.headers["content-type"].encode() + b"\r\n\r\n" + req.content
            )
            body = {
                p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                for p in message.iter_parts()
            }
            markup = json.loads(body["reply_markup"].decode())
        else:
            markup = json.loads(req.content).get("reply_markup", {})
        stripped = {
            "inline_keyboard": [
                [{k: v for k, v in b.items() if k != "icon_custom_emoji_id"} for b in row]
                for row in markup.get("inline_keyboard", [])
            ]
        }
        tg.sent.append((method, {"reply_markup": markup}))
        res = {"message_id": 200 + len(calls), "reply_markup": stripped}
        if method in ("sendPhoto", "editMessageMedia"):
            res["photo"] = [{"file_id": "cached-photo"}]
        return httpx.Response(200, json={"ok": True, "result": res})

    await tg.bot.http.aclose()
    tg.bot.http = httpx.AsyncClient(transport=httpx.MockTransport(strip_request))
    await tg.say("/start")
    assert calls == ["sendPhoto"]
    assert any("icon_custom_emoji_id" in b for b in tg.buttons)
    assert tg.bot._icons_retry_at > 0

    await tg.say("/start")
    assert calls == ["sendPhoto", "sendPhoto"]
    assert all("icon_custom_emoji_id" not in b for b in tg.buttons)
    assert tg.button("Найти билеты")["text"] == "🔎 Найти билеты"


@pytest.mark.asyncio
async def test_board_timetable_buttons_stay_iconless_while_actions_use_pack(tg):
    from avia.clouds.icons import PACK, icon_ids

    tg.bot._icon_ids = icon_ids("")
    await tg.say("LED MRV 21.01")
    assert all("icon_custom_emoji_id" not in b for b in tg.buttons[:4])
    assert tg.button("Следить за ценой")["icon_custom_emoji_id"] == PACK["bell"][1]
    assert tg.button("Даты")["icon_custom_emoji_id"] == PACK["date"][1]
    assert tg.button("Условия")["icon_custom_emoji_id"] == PACK["filter"][1]
    await tg.press("Следить за ценой")
    assert tg.button("Весь маршрут")["icon_custom_emoji_id"] == PACK["flight"][1]
