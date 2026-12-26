"""П31, КТ2, работа 9: ранняя карточка живого поиска под флагом CARD_EARLY (по умолчанию выключен).

Время сжато: секунда прода в тесте — SCALE реальных секунд (10 мс). «Сайт ответил к 10 с» — это 0,1 с настоящего
времени, предохранитель LIVE_SAFETY_SECONDS = 90 с — 0,9 с. Сайт отвечает через Answer.at секунд прода.

Флаг выключен — одна карточка после всех сайтов, как в kt1-all.
Флаг включён — карточка уходит, как только сайтов с ценами не меньше CARD_EARLY_SITES (и кто-то ещё ищет),
или в CARD_EARLY_SECONDS, если к этому моменту цены есть. Поиск идёт дальше, новый минимум обновляет карточку,
в конце та же карточка правится на полную (editMessageText с клавиатурой). Цен к CARD_EARLY_SECONDS нет —
одна карточка в конце, как сейчас.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
import sqlite3
import time
from typing import Any

import pytest

from avia.bot import Bot
from avia.config import Settings, SiteConfig, load_settings
from avia.dialog import SearchCriteria, SearchRequest, Session, Step
from avia.formatting import build_compact_report, money
from avia.metrics import MetricsStore
from avia.models import Offer, Query, SiteResult
from avia.tg_text import html_to_plain

SCALE = 0.01  # реальных секунд на секунду прода
ADMIN_ID = 1
PERSON_ID = 555
DAILY_LIMIT = 40
DIALOG_ID = "d1"
QUERY = Query(origin="MOW", destination="LED", depart=date(2026, 12, 10))
LIVE = ("aviasales", "kupibilet", "tutu", "yandex_travel", "ozon_travel")
TRIAL = "ttravel"  # stage: trial — в живой поиск не идёт (pipeline.search)
NEVER = 10_000.0  # сайт не отвечает до предохранителя
PRICES = {"aviasales": 9000, "kupibilet": 10100, "tutu": 10200, "yandex_travel": 10300, "ozon_travel": 10400}
PENDING = "⏳ {} ещё ищет"
NOT_MODIFIED = (
    "telegram editMessageText: {'ok': False, 'error_code': 400, 'description': "
    "'Bad Request: message is not modified: specified new message content and reply markup are exactly the same'}"
)
NOT_FOUND = (
    "telegram editMessageText: {'ok': False, 'error_code': 400, "
    "'description': 'Bad Request: message to edit not found'}"
)


@dataclass(frozen=True)
class Answer:
    at: float  # секунд прода от старта поиска
    kind: str = "price"  # price — цены; empty — ответил без билетов; error — ошибка сайта; crash — поиск упал
    baggage: str | None = None  # багаж у билета сайта («без багажа» / «с багажом»)


# 4 сайта с ценами к 10 с (последний — к 6 с: запас до проверки времени в 30 с), aviasales — к 45 с
# (самый дешёвый: без него минимум карточки дороже)
PLAN_MAIN = {
    "kupibilet": Answer(3),
    "tutu": Answer(4),
    "yandex_travel": Answer(5),
    "ozon_travel": Answer(6),
    "aviasales": Answer(45),
}


def site_result(site: str, answer: Answer) -> SiteResult:
    if answer.kind == "price":
        offers = [Offer(site, PRICES[site], airline=f"{site}air", baggage=answer.baggage)]
        return SiteResult(site, True, offers, elapsed=answer.at)
    if answer.kind == "empty":
        return SiteResult(site, True, [], elapsed=answer.at)
    return SiteResult(site, False, [], error="таймаут", elapsed=answer.at)


class FakeSearch:
    """pipeline.search: живые сайты (не trial) разом, on_site_done по готовности, итог — в порядке sites."""

    def __init__(self, plan: dict[str, Answer]) -> None:
        self.plan = plan
        self.results: list[SiteResult] | None = None
        self.cancelled = False

    async def __call__(self, q: Query, s: Settings, *, on_site_done: Any = None, **kwargs: Any) -> list[SiteResult]:
        live = [x for x in s.sites if x.enabled and x.stage != "trial"]

        async def one(site: SiteConfig) -> SiteResult:
            answer = self.plan[site.name]
            await asyncio.sleep(answer.at * SCALE)
            if answer.kind == "crash":
                raise RuntimeError(f"{site.name}: парсер упал")
            res = site_result(site.name, answer)
            if on_site_done is not None:
                await on_site_done(res)
            return res

        try:
            self.results = list(await asyncio.gather(*(one(x) for x in live)))
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self.results


@dataclass(frozen=True)
class Call:
    method: str
    params: dict[str, Any]
    t: float  # секунд прода от старта _run_search
    busy: bool  # поиск человека ещё держит busy


class TimedBot(Bot):
    """Пишет вызовы Telegram с моментом и состоянием busy; правка карточки может падать (edit_error)."""

    def __init__(self, settings: Settings, edit_error: str | None = None, html_only: bool = False) -> None:
        super().__init__(settings)
        self.calls: list[Call] = []
        self.next_msg_id = 300
        self.edit_error = edit_error
        self.html_only = html_only  # падает только правка с parse_mode=HTML
        self.t0 = 0.0

    async def call(self, method: str, *, retries: int | None = None, **params: Any) -> Any:
        t = (asyncio.get_running_loop().time() - self.t0) / SCALE
        self.calls.append(Call(method, params, t, PERSON_ID in self.busy))
        if method == "sendMessage":
            self.next_msg_id += 1
            return {"message_id": self.next_msg_id, "chat": {"id": params.get("chat_id")}}
        # правка с клавиатурой — это карточка (сообщение ожидания правится без неё)
        if method == "editMessageText" and self.edit_error and params.get("reply_markup") is not None:
            if not self.html_only or params.get("parse_mode") == "HTML":
                raise RuntimeError(self.edit_error)
        return True


def make_bot(
    tmp_path,
    *,
    early: bool,
    trial: bool = False,
    edit_error: str | None = None,
    html_only: bool = False,
    safety: float = 90,
) -> TimedBot:
    sites = [SiteConfig(name=n, url_template=f"http://{n}/{{origin}}") for n in LIVE]
    if trial:
        sites.append(SiteConfig(name=TRIAL, url_template=f"http://{TRIAL}/{{origin}}", stage="trial"))
    # выключенный флаг — без новых полей: так же собирают Settings все, кто о флаге не знает
    flags = {"card_early": True, "card_early_seconds": 30 * SCALE, "card_early_sites": 4} if early else {}
    settings = Settings(
        sites=sites,
        tg_token="t",
        tg_allowed_ids={ADMIN_ID},
        tg_open=True,
        daily_search_limit=DAILY_LIMIT,
        storage_dir=tmp_path,
        live_safety_seconds=safety * SCALE,
        **flags,
    )
    bot = TimedBot(settings, edit_error=edit_error, html_only=html_only)
    bot.users.register(PERSON_ID, None, "Имя")
    return bot


def spy_store(bot: TimedBot) -> list[list[str]]:
    """Снимки выдачи (store.put) по порядку: какие сайты с ценами в каждом."""
    puts: list[list[str]] = []
    real = bot.store.put

    def put(chat_id, query, results, *args, **kwargs):
        puts.append(sorted(r.site for r in results if r.ok and r.offers))
        return real(chat_id, query, results, *args, **kwargs)

    bot.store.put = put  # type: ignore[method-assign]
    return puts


async def run(bot: TimedBot, monkeypatch, plan: dict[str, Answer], baggage_mode: str = "any") -> FakeSearch:
    search = FakeSearch(plan)
    monkeypatch.setattr("avia.bot.search", search)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id=DIALOG_ID)
    bot.t0 = asyncio.get_running_loop().time()
    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY, baggage_mode=baggage_mode))
    return search


def spy_builds(monkeypatch) -> list[bool]:
    """Сборки карточки в боте по порядку: True — ранняя (с pending_sites), False — обычная, как в kt1-all."""
    import avia.bot

    builds: list[bool] = []
    real = avia.bot.build_compact_report

    def build(*args, **kwargs):
        builds.append("pending_sites" in kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(avia.bot, "build_compact_report", build)
    return builds


def is_card(c: Call) -> bool:
    markup = c.params.get("reply_markup") or {}
    return any(b.get("callback_data") == f"track:{DIALOG_ID}" for row in markup.get("inline_keyboard", []) for b in row)


def cards_sent(bot: TimedBot) -> list[Call]:
    return [c for c in bot.calls if c.method == "sendMessage" and is_card(c)]


def card_edits(bot: TimedBot) -> list[Call]:
    return [c for c in bot.calls if c.method == "editMessageText" and is_card(c)]


def texts(bot: TimedBot) -> list[str]:
    return [html_to_plain(c.params["text"]) for c in bot.calls if c.method in ("sendMessage", "editMessageText")]


def full_chunks(search: FakeSearch) -> list[str]:
    """Полная карточка по итогу поиска — как её собирает бот (история пуста, фильтров нет)."""
    assert search.results is not None
    chunks, _, _ = build_compact_report(QUERY, search.results, SearchCriteria(), baggage_mode="any")
    return chunks


def today_count(bot: TimedBot) -> int:
    with sqlite3.connect(bot.users.path) as db:
        row = db.execute("SELECT search_day, search_count FROM users WHERE tg_id = ?", (PERSON_ID,)).fetchone()
    today = datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d")
    return int(row[1]) if row and row[0] == today else 0


def last_search_row(tmp_path) -> sqlite3.Row:
    with sqlite3.connect(tmp_path / "metrics.sqlite") as db:
        db.row_factory = sqlite3.Row
        return db.execute("SELECT * FROM searches ORDER BY id DESC LIMIT 1").fetchone()


def assert_search_closed(bot: TimedBot) -> None:
    """Конец поиска как в kt1-all: busy пуст, шаг не SEARCHING, попытка списана, ошибки человеку нет."""
    assert PERSON_ID not in bot.busy
    assert bot.dialog.sessions[PERSON_ID].step != Step.SEARCHING
    assert today_count(bot) == 1
    assert not any(t.startswith("⚠️") for t in texts(bot))


# --- флаг выключен -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_off_one_card_after_all_sites_texts_as_now(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=False)
    puts = spy_store(bot)
    builds = spy_builds(monkeypatch)

    search = await run(bot, monkeypatch, PLAN_MAIN)

    assert builds == [False]  # одна сборка, без pending_sites (без него вывод тот же — test_compact_report_*)
    cards = card_edits(bot)
    assert len(cards) == 1
    assert cards[0].t >= 45  # ждала aviasales
    assert not cards_sent(bot)
    assert [cards[0].params["text"]] == full_chunks(search)
    assert not any("ещё ищет" in t for t in texts(bot))
    # сообщение ожидания — первым, убрано после карточки
    assert bot.calls[0].method == "sendMessage" and not is_card(bot.calls[0])
    assert bot.calls[-1].method == "editMessageText"
    assert bot.calls[-1].params["message_id"] == 301
    assert puts == [sorted(LIVE)]
    assert_search_closed(bot)


@pytest.fixture
def no_dotenv(monkeypatch):
    """load_settings не читает .env владельца: флаги — только из окружения теста."""
    dotenv = pytest.importorskip("dotenv")
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)


@pytest.mark.usefixtures("no_dotenv")
def test_flags_default_off(monkeypatch):
    for name in ("CARD_EARLY", "CARD_EARLY_SECONDS", "CARD_EARLY_SITES"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings()
    assert (s.card_early, s.card_early_seconds, s.card_early_sites) == (False, 30.0, 4)
    d = Settings(sites=[])
    assert (d.card_early, d.card_early_seconds, d.card_early_sites) == (False, 30.0, 4)


@pytest.mark.parametrize(
    "env, expected",
    [
        ({"CARD_EARLY": "1", "CARD_EARLY_SECONDS": "25", "CARD_EARLY_SITES": "3"}, (True, 25.0, 3)),
        ({"CARD_EARLY": "0", "CARD_EARLY_SECONDS": "abc", "CARD_EARLY_SITES": "x"}, (False, 30.0, 4)),
        ({"CARD_EARLY": "yes", "CARD_EARLY_SECONDS": "-5", "CARD_EARLY_SITES": "0"}, (False, 30.0, 4)),
    ],
    ids=["on", "bad-numbers", "only-0-1"],
)
@pytest.mark.usefixtures("no_dotenv")
def test_flags_from_env(monkeypatch, env, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    s = load_settings()
    assert (s.card_early, s.card_early_seconds, s.card_early_sites) == expected


# --- флаг включён --------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_early_card_at_four_sites_then_edit_to_full(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True, trial=True)
    puts = spy_store(bot)
    builds = spy_builds(monkeypatch)

    search = await run(bot, monkeypatch, PLAN_MAIN)

    assert builds == [True, False]  # ранняя с «ещё ищет», полная — обычной сборкой
    cards = cards_sent(bot)
    assert len(cards) == 1
    card = cards[0]
    assert 6 <= card.t < 30  # по четырём сайтам, не по времени и не по aviasales
    assert card.busy  # поиск идёт дальше: busy держим до конца, как в kt1-all
    early_text = html_to_plain(card.params["text"])
    assert "Проверено 4 из 5 сервисов · поиск продолжается" in early_text
    assert TRIAL not in early_text  # пробный сайт в живом поиске не участвует — «ещё ищет» про него нет
    assert money(PRICES["kupibilet"], "RUB") in early_text
    assert money(PRICES["aviasales"], "RUB") not in early_text

    edits = card_edits(bot)
    assert len(edits) == 1
    edit = edits[0]
    assert edit.t >= 45
    assert edit.params["message_id"] == 302  # 301 — сообщение ожидания, 302 — карточка
    assert edit.params["parse_mode"] == "HTML"
    assert [edit.params["text"]] == full_chunks(search)
    assert "ещё ищет" not in html_to_plain(edit.params["text"])
    # клавиатура та же: кнопки того же диалога, «Следить» и «Глубокий поиск» на месте
    callbacks = {b["callback_data"] for row in edit.params["reply_markup"]["inline_keyboard"] for b in row}
    assert {f"track:{DIALOG_ID}", f"repeat:{DIALOG_ID}", f"dates:{DIALOG_ID}"} <= callbacks
    # снимок выдачи: сначала ранний (4 сайта), после правки — полный (5)
    assert puts == [sorted(LIVE[1:]), sorted(LIVE)]
    assert bot.calls[-1].method == "deleteMessage" and bot.calls[-1].params["message_id"] == 301
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_early_card_at_30s_with_two_sites(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    puts = spy_store(bot)
    plan = {
        "kupibilet": Answer(3),
        "tutu": Answer(5),
        "aviasales": Answer(60),
        "yandex_travel": Answer(65),
        "ozon_travel": Answer(70),
    }

    search = await run(bot, monkeypatch, plan)

    cards = cards_sent(bot)
    assert len(cards) == 1
    assert 30 <= cards[0].t < 60
    early_text = html_to_plain(cards[0].params["text"])
    assert "Проверено 2 из 5 сервисов · поиск продолжается" in early_text
    edits = card_edits(bot)
    assert len(edits) == 2
    improved, final = edits
    assert 60 <= improved.t < 70 <= final.t
    assert improved.params["message_id"] == final.params["message_id"] == 302
    assert money(PRICES["aviasales"], "RUB") in improved.params["text"]
    assert "поиск продолжается" in improved.params["text"]
    assert [final.params["text"]] == full_chunks(search)
    assert puts == [["kupibilet", "tutu"], ["aviasales", "kupibilet", "tutu"], sorted(LIVE)]
    row = last_search_row(tmp_path)
    assert row["card_min_price"] == PRICES["kupibilet"]
    assert row["full_min_price"] == PRICES["aviasales"]
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_live_price_sequence_on_one_card(tmp_path, monkeypatch):
    """Порядок ответов из рабочего поиска. Каждый следующий минимум приходит до финала."""
    bot = make_bot(tmp_path, early=True, safety=500)
    bot.s.card_early_sites = 2
    prices = [
        ("yandex_travel", 193708), ("google_flights", 184834), ("city_travel", 107541),
        ("aviasales", 72754), ("ozon_travel", 100829), ("aviakassa", 71262),
        ("ttravel", 129381), ("tutu", 111349), ("kupibilet", None),
    ]
    bot.s.sites = [SiteConfig(name, "https://example.org") for name, _ in prices]
    ready = asyncio.Event()
    real_put = bot.store.put

    def put(*args, **kwargs):
        snap = real_put(*args, **kwargs)
        ready.set()
        return snap

    async def staged(q, s, *, on_site_done, **kwargs):
        results = []
        for site, price in prices:
            row = SiteResult(site, price is not None, [Offer(site, price)] if price else [])
            results.append(row)
            await on_site_done(row)
            if price in {184834, 107541, 72754, 71262}:
                await asyncio.wait_for(ready.wait(), 1)
                ready.clear()
        return results

    monkeypatch.setattr(bot.store, "put", put)
    monkeypatch.setattr("avia.bot.search", staged)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id=DIALOG_ID)
    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))
    assert len(cards_sent(bot)) == 1
    early, *edits = cards_sent(bot) + card_edits(bot)
    assert [c.params["message_id"] for c in edits] == [302] * 4
    for c, price in zip([early, *edits], [184834, 107541, 72754, 71262, 71262], strict=True):
        assert money(price, "RUB") in html_to_plain(c.params["text"])
        assert ("поиск продолжается" in c.params["text"]) == (c is not edits[-1])
    row = last_search_row(tmp_path)
    assert (row["card_min_price"], row["full_min_price"]) == (184834, 71262)
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_card_waits_for_matching_currency_and_filters_out_invalid_prices(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    bot.s.card_early_sites = 1
    ready = asyncio.Event()
    real_send = bot._send_early_card

    async def early(*args, **kwargs):
        card = await real_send(*args, **kwargs)
        if card is not None:
            ready.set()
        return card

    async def staged(q, s, *, on_site_done, **kwargs):
        first = SiteResult("tutu", True, [Offer("tutu", 99, "USD"), Offer("tutu", 0)])
        second = site_result("kupibilet", Answer(1))
        await on_site_done(first)
        await on_site_done(second)
        await asyncio.wait_for(ready.wait(), 1)
        last = site_result("aviasales", Answer(2))
        await on_site_done(last)
        return [first, second, last]

    monkeypatch.setattr(bot, "_send_early_card", early)
    monkeypatch.setattr("avia.bot.search", staged)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id=DIALOG_ID)
    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))
    assert money(10100, "RUB") in cards_sent(bot)[0].params["text"]
    assert [o.price for o in bot.store.get(PERSON_ID).pool] == [9000, 10100]
    row = last_search_row(tmp_path)
    assert (row["card_min_price"], row["full_min_price"]) == (10100, 9000)
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_price_updates_only_for_matching_fares(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    bot.s.card_early_sites = 1
    plan = {
        "ozon_travel": Answer(3, baggage="с багажом"),
        "aviasales": Answer(15),  # дешевле остальных, багаж неизвестен
        "kupibilet": Answer(25, baggage="без багажа"),
        "tutu": Answer(40, baggage="с багажом"),
        "yandex_travel": Answer(60, baggage="с багажом"),
    }
    await run(bot, monkeypatch, plan, baggage_mode="with")
    improved, final = card_edits(bot)
    assert 40 <= improved.t < 60 <= final.t
    assert money(PRICES["tutu"], "RUB") in improved.params["text"]
    row = last_search_row(tmp_path)
    assert (row["card_min_price"], row["full_min_price"]) == (10400, 10200)
    assert_search_closed(bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [False, True])
async def test_failed_or_slow_edit_keeps_last_shown_snapshot_and_final(tmp_path, monkeypatch, slow):
    bot = make_bot(tmp_path, early=True)
    bot.s.card_early_sites = 1
    puts = spy_store(bot)
    call = bot.call
    attempts = []
    cancelled = False

    async def flaky(method, **params):
        nonlocal cancelled
        if method == "editMessageText" and params.get("reply_markup") and "поиск продолжается" in params["text"]:
            attempts.append(params["text"])
            if slow:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled = True
            if len(attempts) == 1:
                raise RuntimeError(NOT_FOUND)
        return await call(method, **params)

    monkeypatch.setattr(bot, "call", flaky)
    plan = {
        "kupibilet": Answer(3), "aviasales": Answer(15), "tutu": Answer(30),
        "yandex_travel": Answer(45), "ozon_travel": Answer(60),
    }
    search = await run(bot, monkeypatch, plan)
    assert cancelled == slow
    assert len(attempts) == (1 if slow else 2)
    assert all(money(PRICES["aviasales"], "RUB") in text for text in attempts)
    assert puts == [["kupibilet"], *([] if slow else [sorted(LIVE[:3])]), sorted(LIVE)]
    assert len(cards_sent(bot)) == 1
    assert [card_edits(bot)[-1].params["text"]] == full_chunks(search)
    assert not bot._early_boards
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_no_prices_by_30s_one_card_at_end(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    puts = spy_store(bot)
    plan = {  # к 30 с цен нет; потом цены у трёх — до четырёх сайтов с ценами не дойти
        "kupibilet": Answer(3, "error"),
        "tutu": Answer(5, "empty"),
        "yandex_travel": Answer(50),
        "ozon_travel": Answer(55),
        "aviasales": Answer(60),
    }

    search = await run(bot, monkeypatch, plan)

    cards = card_edits(bot)
    assert len(cards) == 1
    assert cards[0].t >= 60
    assert not cards_sent(bot)
    assert [cards[0].params["text"]] == full_chunks(search)
    assert not any("ещё ищет" in t for t in texts(bot))
    assert puts == [["aviasales", "ozon_travel", "yandex_travel"]]
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_all_sites_answered_before_trigger_one_card(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    plan = {  # четвёртый сайт с ценами — последний ответивший: ждать некого, карточка одна
        "kupibilet": Answer(5, "error"),
        "tutu": Answer(8),
        "yandex_travel": Answer(10),
        "ozon_travel": Answer(12),
        "aviasales": Answer(20),
    }

    search = await run(bot, monkeypatch, plan)

    cards = card_edits(bot)
    assert len(cards) == 1 and cards[0].t >= 20
    assert not cards_sent(bot)
    assert [cards[0].params["text"]] == full_chunks(search)
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_safety_after_early_card_edits_to_what_answered(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    # Внутренний маршрут. Даже при таймауте не считаем отключённый для него API отсутствующим.
    bot.s.serpapi_key = "test"
    bot.s.sites.append(SiteConfig("google_flights", "https://example.org", source="api", parser="google_flights"))
    puts = spy_store(bot)
    plan = {**PLAN_MAIN, "aviasales": Answer(NEVER), "google_flights": Answer(NEVER)}

    search = await run(bot, monkeypatch, plan)

    assert search.cancelled
    cards = cards_sent(bot)
    assert len(cards) == 1 and 6 <= cards[0].t < 30
    edits = card_edits(bot)
    assert len(edits) == 1
    assert 90 <= edits[0].t < 140  # предохранитель 90 с
    full_text = html_to_plain(edits[0].params["text"])
    assert "Проверено 4 из 5 сервисов" in full_text
    assert last_search_row(tmp_path)["sites_total"] == 5
    assert "ещё ищет" not in full_text
    assert puts == [sorted(LIVE[1:]), sorted(LIVE[1:])]
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_card_edit_not_modified_does_not_break_search(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True, edit_error=NOT_MODIFIED)
    puts = spy_store(bot)

    await run(bot, monkeypatch, PLAN_MAIN)

    assert len(card_edits(bot)) == 1  # правка была и упала
    assert len(cards_sent(bot)) == 1  # «не изменено» — карточка уже такая, второй не шлём
    assert puts == [sorted(LIVE[1:]), sorted(LIVE)]
    assert bot.calls[-1].method == "deleteMessage"
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_card_edit_failed_sends_full_card_anew(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True, edit_error=NOT_FOUND)
    puts = spy_store(bot)

    search = await run(bot, monkeypatch, PLAN_MAIN)

    assert len(card_edits(bot)) == 1
    cards = cards_sent(bot)
    assert len(cards) == 2  # карточку не поправить (её удалили и т. п.) — полная уходит новым сообщением
    assert [cards[1].params["text"]] == full_chunks(search)
    assert puts == [sorted(LIVE[1:]), sorted(LIVE)]
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_full_card_longer_than_one_message_rest_sent_after(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    real_build = build_compact_report

    def build(q, results, criteria, **kwargs):
        chunks, flat, pool = real_build(q, results, criteria, **kwargs)
        if kwargs.get("pending_sites"):
            return chunks, flat, pool
        return [*chunks, "хвост полной карточки"], flat, pool  # полная не влезла в одно сообщение

    monkeypatch.setattr("avia.bot.build_compact_report", build)

    search = await run(bot, monkeypatch, PLAN_MAIN)

    edits = card_edits(bot)
    assert len(edits) == 1
    assert [edits[0].params["text"]] == full_chunks(search)
    tail = [c for c in bot.calls if c.method == "sendMessage" and c.params["text"] == "хвост полной карточки"]
    assert len(tail) == 1 and tail[0].t >= edits[0].t
    assert "reply_markup" not in tail[0].params  # клавиатура осталась на карточке
    assert len(cards_sent(bot)) == 1
    assert_search_closed(bot)

@pytest.mark.asyncio
async def test_card_edit_html_rejected_retried_as_plain_text(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True, html_only=True,
                   edit_error="telegram editMessageText: Bad Request: can't parse entities: unclosed tag")

    search = await run(bot, monkeypatch, PLAN_MAIN)

    edits = card_edits(bot)
    assert [e.params.get("parse_mode") for e in edits] == ["HTML", None]  # как send: повтор без разметки
    assert edits[1].params["text"] == html_to_plain(full_chunks(search)[0])
    assert len(cards_sent(bot)) == 1
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_snapshot_error_after_early_card_keeps_one_card(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    real = bot.store.put
    calls: list[int] = []

    def put(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("снимок не сохранился")
        return real(*args, **kwargs)

    bot.store.put = put  # type: ignore[method-assign]

    search = await run(bot, monkeypatch, PLAN_MAIN)

    assert len(cards_sent(bot)) == 1  # карточка ушла — второй не будет, только правка
    edits = card_edits(bot)
    assert len(edits) == 1 and [edits[0].params["text"]] == full_chunks(search)
    assert bot.store.get(PERSON_ID) is not None  # полный снимок
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_search_error_after_early_card_as_in_kt1_all(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)

    await run(bot, monkeypatch, {**PLAN_MAIN, "aviasales": Answer(45, "crash")})

    assert len(cards_sent(bot)) == 1  # ранняя ушла
    assert card_edits(bot) == []
    assert any(t.startswith("⚠️") for t in texts(bot))  # исключение поиска — как в kt1-all: ошибка и возврат
    assert today_count(bot) == 0
    assert PERSON_ID not in bot.busy
    assert bot.dialog.sessions[PERSON_ID].step != Step.SEARCHING


@pytest.mark.asyncio
async def test_no_early_card_when_filters_leave_nothing(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    no_bag = {site: Answer(a.at, baggage="без багажа") for site, a in PLAN_MAIN.items()}
    plan = {**no_bag, "aviasales": Answer(45, baggage="с багажом")}

    await run(bot, monkeypatch, plan, baggage_mode="with")

    cards = card_edits(bot)  # «Билетов не нашлось» с «ещё ищет» не шлём: ждём, одна карточка в конце
    assert len(cards) == 1 and cards[0].t >= 45
    assert not cards_sent(bot)
    assert money(PRICES["aviasales"], "RUB") in html_to_plain(cards[0].params["text"])
    row = last_search_row(tmp_path)
    assert row["card_seconds"] == row["total_seconds"]
    assert row["card_min_price"] == row["full_min_price"] == PRICES["aviasales"]  # минимум после фильтра багажа
    assert_search_closed(bot)


@pytest.mark.asyncio
async def test_safety_before_early_seconds_one_card(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True, safety=15)
    plan = {**{site: Answer(NEVER) for site in LIVE}, "kupibilet": Answer(3), "tutu": Answer(5)}

    await run(bot, monkeypatch, plan)

    cards = card_edits(bot)
    assert len(cards) == 1 and 15 <= cards[0].t < 60  # предохранитель раньше CARD_EARLY_SECONDS
    assert not cards_sent(bot)
    assert not any("ещё ищет" in t for t in texts(bot))
    assert_search_closed(bot)


def test_compact_report_pending_lines_only_when_given():
    results = [site_result("kupibilet", Answer(3)), SiteResult("tutu", False, [], error="таймаут")]

    base, _, _ = build_compact_report(QUERY, results, SearchCriteria())
    same, _, _ = build_compact_report(QUERY, results, SearchCriteria(), pending_sites=[])
    early, _, _ = build_compact_report(QUERY, results, SearchCriteria(), pending_sites=["aviasales", "ozon_travel"])

    assert same == base
    plain = html_to_plain(early[0])
    assert "Проверено 1 из 4 сервисов · поиск продолжается" in plain
    assert "Проверено 1 из 2 сервисов" in html_to_plain(base[0])


# --- метрики в searches --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metrics_flag_off_card_equals_full(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=False)

    await run(bot, monkeypatch, PLAN_MAIN)

    row = last_search_row(tmp_path)
    assert row["card_seconds"] == row["total_seconds"]
    assert row["card_sites_ok"] == row["sites_ok"] == 5
    assert row["card_min_price"] == row["full_min_price"] == PRICES["aviasales"]


@pytest.mark.asyncio
async def test_metrics_flag_on_early_card(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)

    await run(bot, monkeypatch, PLAN_MAIN)

    row = last_search_row(tmp_path)
    assert 6 * SCALE <= row["card_seconds"] < 30 * SCALE
    assert row["total_seconds"] >= 45 * SCALE
    assert row["card_sites_ok"] == 4
    assert row["sites_ok"] == 5
    assert row["card_min_price"] == PRICES["kupibilet"]  # промах: aviasales дешевле, но в карточку не успел
    assert row["full_min_price"] == PRICES["aviasales"]


@pytest.mark.asyncio
async def test_metrics_flag_on_no_early_card_same_as_off(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, early=True)
    plan = {**PLAN_MAIN, "kupibilet": Answer(40), "tutu": Answer(41), "yandex_travel": Answer(42),
            "ozon_travel": Answer(43, "error"), "aviasales": Answer(50)}

    await run(bot, monkeypatch, plan)

    row = last_search_row(tmp_path)
    assert row["card_seconds"] == row["total_seconds"]
    assert row["card_sites_ok"] == row["sites_ok"] == 4
    assert row["card_min_price"] == row["full_min_price"] == PRICES["aviasales"]


def test_metrics_migration_adds_card_columns(tmp_path):
    path = tmp_path / "old_metrics.sqlite"
    with sqlite3.connect(path) as db:  # searches до П31: без колонок card_*
        db.execute(
            "CREATE TABLE searches (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, source TEXT NOT NULL,"
            " total_seconds REAL NOT NULL, first_seconds REAL, sites_total INTEGER NOT NULL,"
            " sites_ok INTEGER NOT NULL, queue_seconds REAL, cls TEXT)"
        )
        db.execute(
            "INSERT INTO searches (ts, source, total_seconds, sites_total, sites_ok) VALUES (1.0, 'user', 40.0, 5, 5)"
        )
    store = MetricsStore(path)
    results = [SiteResult("kupibilet", True, [Offer("kupibilet", 10100)], elapsed=6.0)]

    store.record_search("user", 41.0, results, card_seconds=12.5, card_sites_ok=1,
                        card_min_price=10100.0, full_min_price=9000.0)
    store.record_search("bg", 50.0, results)

    with sqlite3.connect(path) as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(searches)")}
        rows = db.execute(
            "SELECT source, card_seconds, card_sites_ok, card_min_price, full_min_price FROM searches ORDER BY id"
        ).fetchall()
    assert {"card_seconds", "card_sites_ok", "card_min_price", "full_min_price"} <= cols
    assert rows == [
        ("user", None, None, None, None),  # старая строка — NULL
        ("user", 12.5, 1, 10100.0, 9000.0),
        ("bg", None, None, None, None),  # фон и подписки карточки не шлют
    ]
