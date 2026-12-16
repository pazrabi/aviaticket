"""КТ6, работа 1: SUB_NOTIFY_MIN_PCT — уведомления по подпискам без мелкого шума.

При min_pct > 0 и известной опоре (last_notified_price, а без уведомлений — первая цена подписки)
«новый минимум» и «упала на …» добавляются, только если цена ниже опоры не меньше чем на min_pct %.
Остальные причины, пауза, дедупликация, текст и NotifyRules() по умолчанию — как раньше.

Все объекты с новым полем (NotifyRules(min_pct=…), Settings(sub_notify_min_pct=…)) создаются внутри тестов:
на базе без поля падает каждый новый тест, а сбор модуля проходит.
"""
from __future__ import annotations

import asyncio
from datetime import date
import itertools
from typing import Any

import pytest

from avia.bot import Bot
from avia.config import Settings, load_settings
from avia.criteria import SearchCriteria
from avia.models import Offer, Query, SiteResult
from avia.scheduler import Scheduler
from avia.subscriptions import NotifyRules, Subscription, SubscriptionStore, evaluate

NOW = 1_700_000_000.0
LONG_AGO = NOW - 30 * 86400.0  # пауза (3 ч) давно прошла
REF = 30_000
DROP = ("новый минимум", "упала на ")  # причины, которые фильтрует min_pct


def sub_state(**kw: Any) -> Subscription:
    params: dict[str, Any] = {
        "id": 1,
        "chat_id": 101,
        "origin": "MOW",
        "destination": "AER",
        "depart": date(2026, 12, 20),
    }
    params.update(kw)
    return Subscription(**params)


def notified(price: int = REF, min_price: int | None = REF, **kw: Any) -> Subscription:
    """Опора — прошлое уведомление по цене price."""
    return sub_state(last_notified_at=LONG_AGO, last_notified_price=price, last_notified_offer_id="old", min_price=min_price, **kw)


def reasons(sub: Subscription, price: int, min_pct: float | None, *, recent: list[int] | None = None,
            reference_price: int | None = None, offer_id: str | None = "new") -> list[str]:
    rules = NotifyRules() if min_pct is None else NotifyRules(min_pct=min_pct)
    return evaluate(sub, price, offer_id, NOW, list(recent or []), rules, reference_price=reference_price)


def strip_drop(rs: list[str]) -> list[str]:
    return [r for r in rs if not r.startswith(DROP)]


# --- примеры задания: опора 30 000 ---

@pytest.mark.parametrize(
    ("price", "at_3", "at_0"),
    [
        (29_500, [], ["упала на 500 ₽ (2%)"]),  # −1,7 %, но ≥ 500 ₽: раньше «упала», теперь молчим
        (29_000, ["упала на 1000 ₽ (3%)"], ["упала на 1000 ₽ (3%)"]),  # −3,3 %
        (29_100, ["упала на 900 ₽ (3%)"], ["упала на 900 ₽ (3%)"]),  # ровно 3 % — уведомляем
        (29_101, [], ["упала на 899 ₽ (3%)"]),  # 2,997 % — молчим
    ],
)
def test_drop_from_last_notified_price(price, at_3, at_0):
    sub = notified(min_price=25_000)  # исторический минимум ниже — «новый минимум» не мешает
    assert reasons(sub, price, 3) == at_3
    assert reasons(sub, price, 0) == at_0


@pytest.mark.parametrize(
    ("price", "at_3", "at_0"),
    [
        (29_999, [], ["новый минимум"]),  # ниже минимума на 1 ₽ — молчим
        (28_500, ["новый минимум", "упала на 1500 ₽ (5%)"], ["новый минимум", "упала на 1500 ₽ (5%)"]),  # −5 %
    ],
)
def test_new_minimum_from_last_notified_price(price, at_3, at_0):
    sub = notified(min_price=REF)
    assert reasons(sub, price, 3) == at_3
    assert reasons(sub, price, 0) == at_0


@pytest.mark.parametrize(
    ("price", "at_3", "at_0"),
    [
        (29_500, [], ["новый минимум", "упала на 500 ₽ (2%)"]),
        (29_999, [], ["новый минимум"]),
        (29_000, ["новый минимум", "упала на 1000 ₽ (3%)"], ["новый минимум", "упала на 1000 ₽ (3%)"]),
        (28_500, ["новый минимум", "упала на 1500 ₽ (5%)"], ["новый минимум", "упала на 1500 ₽ (5%)"]),
    ],
)
def test_reference_is_first_price_when_never_notified(price, at_3, at_0):
    sub = sub_state(min_price=REF)  # уведомлений не было: опора — первая цена подписки
    assert reasons(sub, price, 3, reference_price=REF) == at_3
    assert reasons(sub, price, 0, reference_price=REF) == at_0


def test_min_pct_is_fractional():
    sub = notified(min_price=25_000)
    assert reasons(sub, 29_250, 2.5) == ["упала на 750 ₽ (2%)"]  # ровно 2,5 %
    assert reasons(sub, 29_260, 2.5) == []


# --- первое уведомление: опоры нет — как сейчас ---

@pytest.mark.parametrize("price", [29_999, 29_000, 25_000])
def test_no_reference_works_as_now(price):
    sub = sub_state(min_price=REF, threshold=29_999)
    assert reasons(sub, price, 3) == reasons(sub, price, 0) == reasons(sub, price, None)
    assert reasons(sub, price, 3)[0] == "новый минимум"  # даже на 1 ₽ ниже минимума


# --- прочие причины при min_pct=3 — как при 0 ---

def test_threshold_kept_when_drop_is_filtered():
    sub = notified(min_price=25_000, threshold=29_600)
    assert reasons(sub, 29_500, 0) == ["упала на 500 ₽ (2%)", "ниже вашего порога 29600 ₽"]
    assert reasons(sub, 29_500, 3) == ["ниже вашего порога 29600 ₽"]


def test_below_usual_kept_when_drop_is_filtered():
    sub = notified(min_price=25_000)
    recent = [35_000] * 5
    assert reasons(sub, 29_500, 0, recent=recent) == ["упала на 500 ₽ (2%)", "на 16% ниже обычного"]
    assert reasons(sub, 29_500, 3, recent=recent) == ["на 16% ниже обычного"]


@pytest.mark.parametrize("price", [33_000, 31_000, 30_500])
def test_rise_as_at_zero(price):
    sub = notified(min_price=25_000)
    assert reasons(sub, price, 3) == reasons(sub, price, 0)
    if price == 33_000:
        assert reasons(sub, price, 3) == ["подорожала на 3000 ₽ (10%)"]


def test_rise_rule_not_unlocked_by_hidden_new_minimum():
    """«подорожала» смотрит на сам факт нового минимума, а не на то, попал ли он в причины."""
    sub = notified(min_price=34_000)  # минимум выше опоры (в базе так не бывает, но evaluate — чистая функция)
    assert reasons(sub, 33_000, 0) == ["новый минимум"]
    assert reasons(sub, 33_000, 3) == []


def test_pause_and_dedup_as_at_zero():
    recent_notify = notified(min_price=25_000)
    recent_notify.last_notified_at = NOW - 60
    assert reasons(recent_notify, 20_000, 3) == reasons(recent_notify, 20_000, 0) == []
    same = notified(min_price=25_000)
    assert reasons(same, REF, 3, offer_id="old") == reasons(same, REF, 0, offer_id="old") == []


# --- сетка: флаг 0 — то же, что сейчас; флаг 3 — минус «новый минимум» и «упала» при падении < 3 % ---

PRICES = [20_000, 25_000, 28_500, 29_000, 29_100, 29_101, 29_500, 29_999, 30_000, 30_001, 31_000, 33_000, 34_000, 40_000]
RECENTS = [[], [35_000] * 5, [30_000] * 5]


def grid_states() -> list[tuple[str, Subscription, int | None]]:
    states: list[tuple[str, Subscription, int | None]] = []
    for min_price, threshold in itertools.product([None, 25_000, 29_500, REF, 34_000], [None, 29_600]):
        tag = f"min={min_price},thr={threshold}"
        states.append((f"none {tag}", sub_state(min_price=min_price, threshold=threshold), None))
        states.append((f"first {tag}", sub_state(min_price=min_price, threshold=threshold), REF))
        states.append((f"notified {tag}", notified(min_price=min_price, threshold=threshold), None))
        states.append((f"notified+first {tag}", notified(price=31_000, min_price=min_price, threshold=threshold), REF))
    paused = notified(min_price=25_000)
    paused.last_notified_at = NOW - 60
    states.append(("paused", paused, None))
    states.append(("zero ref", sub_state(min_price=25_000), 0))
    return states


def test_grid_flag_zero_same_as_default_rules():
    calls = 0
    for (name, sub, ref), price, recent, offer in itertools.product(grid_states(), PRICES, RECENTS, ["new", "old"]):
        base = evaluate(sub, price, offer, NOW, list(recent), NotifyRules(), reference_price=ref)
        assert evaluate(sub, price, offer, NOW, list(recent), NotifyRules(min_pct=0), reference_price=ref) == base, name
        assert evaluate(sub, price, offer, NOW, list(recent), NotifyRules(min_pct=0.0), reference_price=ref) == base, name
        assert evaluate(sub, price, offer, NOW, list(recent), reference_price=ref) == base, name
        assert evaluate(sub, price, offer, NOW, list(recent), None, reference_price=ref) == base, name
        if ref is not None:
            assert evaluate(sub, price, offer, NOW, list(recent), ref) == base, name  # старый вызов: опора вместо правил
        calls += 1
    assert calls == len(grid_states()) * len(PRICES) * len(RECENTS) * 2


def test_grid_flag_three_only_drops_small_falls():
    changed = 0
    for (name, sub, ref_first), price, recent, offer in itertools.product(grid_states(), PRICES, RECENTS, ["new", "old"]):
        at_0 = evaluate(sub, price, offer, NOW, list(recent), NotifyRules(min_pct=0), reference_price=ref_first)
        at_3 = evaluate(sub, price, offer, NOW, list(recent), NotifyRules(min_pct=3), reference_price=ref_first)
        ref = sub.last_notified_price if sub.last_notified_price is not None else ref_first
        small = ref is not None and ref > 0 and (ref - price) * 100 < 3 * ref
        expected = strip_drop(at_0) if small else at_0
        assert at_3 == expected, (name, price, recent, offer)
        changed += at_3 != at_0
    assert changed > 0


# --- накопление через настоящий Scheduler и SubscriptionStore ---

class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


async def run_prices(tmp_path, prices: list[int], rules_factory) -> tuple[list[str], SubscriptionStore, int]:
    """Проверки подписки подряд по ценам prices (через 4 ч: опрос и пауза прошли); тексты уведомлений."""
    store = SubscriptionStore(tmp_path / "subs.db")
    clock = Clock()
    q = Query(origin="KUF", destination="EVN", depart=date(2026, 12, 10), adults=1)
    sub = store.create(chat_id=101, query=q, baggage_mode="any", criteria=SearchCriteria(), now=clock())
    current = {"price": prices[0]}
    sent: list[str] = []

    async def search_fn(query: Query) -> list[SiteResult]:
        offer = Offer(site="aviasales", price=current["price"], currency="RUB", url=f"https://site.ru/{current['price']}")
        return [SiteResult(site="aviasales", ok=True, offers=[offer])]

    async def notify_fn(chat_id: int, text: str, markup: dict | None) -> None:
        sent.append(text)

    sched = Scheduler(store=store, search_fn=search_fn, notify_fn=notify_fn, rules=rules_factory(),
                      clock=clock, today=lambda: date(2026, 12, 1))
    for i, price in enumerate(prices):
        current["price"] = price
        await sched.run_once()
        clock.now += 4 * 3600
    return sent, store, sub.id


@pytest.mark.asyncio
async def test_accumulation_from_last_notification(tmp_path):
    # 31 600 — первая цена; 30 000 — уведомление (−5,1 %, опора 30 000); 29 500 — молчим; 29 000 — от 30 000
    sent, store, sid = await run_prices(tmp_path / "a", [31_600, 30_000, 29_500, 29_000], lambda: NotifyRules(min_pct=3))
    assert len(sent) == 2
    assert "Цена снизилась на 1\xa0600\xa0₽ (−5%)" in sent[0]
    assert "Цена снизилась на 1\xa0000\xa0₽ (−3%)" in sent[1]  # 1000 ₽ от 30 000, а не 500 ₽ от 29 500
    assert store.get(sid).last_notified_price == 29_000

    # после молчаливой проверки 29 500: цена записана (минимум 29 500), опора осталась 30 000
    silent, store3, sid3 = await run_prices(tmp_path / "c", [31_600, 30_000, 29_500], lambda: NotifyRules(min_pct=3))
    assert len(silent) == 1
    sub = store3.get(sid3)
    assert sub.min_price == 29_500 and sub.last_notified_price == 30_000

    sent0, _, _ = await run_prices(tmp_path / "b", [31_600, 30_000, 29_500, 29_000], lambda: NotifyRules(min_pct=0))
    assert len(sent0) == 3
    assert "Цена снизилась на 500\xa0₽ (−2%)" in sent0[1] and "Цена снизилась на 500\xa0₽ (−2%)" in sent0[2]


@pytest.mark.asyncio
async def test_accumulation_from_first_price(tmp_path):
    # уведомлений ещё не было: опора — первая цена 30 000
    sent, store, sid = await run_prices(tmp_path / "a", [30_000, 29_500, 29_000], lambda: NotifyRules(min_pct=3))
    assert len(sent) == 1
    assert "29\xa0000\xa0₽" in sent[0] and "Цена снизилась на 1\xa0000\xa0₽ (−3%)" in sent[0]
    assert store.get(sid).last_notified_price == 29_000

    sent0, _, _ = await run_prices(tmp_path / "b", [30_000, 29_500, 29_000], lambda: NotifyRules(min_pct=0))
    assert len(sent0) == 2
    assert "Цена снизилась на 500\xa0₽ (−2%)" in sent0[0]


# --- настройка SUB_NOTIFY_MIN_PCT ---

def test_settings_default_zero():
    assert Settings(sites=[]).sub_notify_min_pct == 0.0


@pytest.mark.parametrize(("raw", "value"), [(None, 0.0), ("", 0.0), ("  ", 0.0), ("0", 0.0), ("3", 3.0),
                                             ("2.5", 2.5), (" 3 ", 3.0), ("50", 50.0)])
def test_settings_reads_flag(monkeypatch, raw, value):
    if raw is None:
        monkeypatch.delenv("SUB_NOTIFY_MIN_PCT", raising=False)
    else:
        monkeypatch.setenv("SUB_NOTIFY_MIN_PCT", raw)
    assert load_settings().sub_notify_min_pct == value


@pytest.mark.parametrize("raw", ["-1", "51", "abc", "nan", "inf", "2,5"])
def test_settings_rejects_bad_flag(monkeypatch, raw):
    monkeypatch.setenv("SUB_NOTIFY_MIN_PCT", raw)
    with pytest.raises(ValueError) as err:
        load_settings()
    text = str(err.value)
    assert "SUB_NOTIFY_MIN_PCT" in text and repr(raw) in text and "0" in text and "50" in text


# --- bot.py передаёт правила в Scheduler только при флаге > 0 ---

class SchedulerSpy:
    made: list[dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        SchedulerSpy.made.append(kwargs)

    async def run_forever(self) -> None:
        await asyncio.sleep(3600)


async def scheduler_kwargs(bot: Bot, monkeypatch) -> dict[str, Any]:
    SchedulerSpy.made = []
    monkeypatch.setattr("avia.bot.Scheduler", SchedulerSpy)

    async def call(method: str, **params: Any) -> Any:
        if method == "getUpdates":
            raise asyncio.CancelledError()
        return {}

    bot.call = call  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await bot.run()
    for task in (bot._scheduler_task, getattr(bot, "_maintenance_task", None)):
        if task is not None:
            task.cancel()
    assert len(SchedulerSpy.made) == 1
    return SchedulerSpy.made[0]


def bot_settings(tmp_path, **flags: Any) -> Settings:
    return Settings(sites=[], tg_token="t", tg_allowed_ids={1}, tg_open=True, storage_dir=tmp_path, **flags)


@pytest.mark.asyncio
async def test_bot_flag_zero_scheduler_without_rules(tmp_path, monkeypatch):
    kwargs = await scheduler_kwargs(Bot(bot_settings(tmp_path, sub_notify_min_pct=0.0)), monkeypatch)
    assert "rules" not in kwargs  # как сейчас: Scheduler берёт NotifyRules() сам


@pytest.mark.asyncio
async def test_bot_flag_on_passes_min_pct(tmp_path, monkeypatch):
    kwargs = await scheduler_kwargs(Bot(bot_settings(tmp_path, sub_notify_min_pct=3.0)), monkeypatch)
    assert kwargs["rules"] == NotifyRules(min_pct=3.0)  # прочие правила — по умолчанию
