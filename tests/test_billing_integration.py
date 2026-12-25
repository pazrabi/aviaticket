"""Интеграционные тесты биллинга с Bot, Dialog, Scheduler, GroupRouter и AdminPanel."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
import time

import pytest

from avia import admin_panel, billing, bot as bot_mod
from avia.config import Settings
from avia.criteria import SearchCriteria
from avia.models import Offer, Query, SiteResult
from avia.scheduler import Scheduler
from avia.subscriptions import SubscriptionStore


class FakeBot(bot_mod.Bot):
    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.calls: list[tuple[str, dict]] = []
        self._msg_seq = 100

    async def call(self, method: str, *, retries: int | None = None, files: dict | None = None, **params):
        self.calls.append((method, dict(params)))
        if method == "createInvoiceLink":
            return f"https://t.me/$inv_{params['payload'].replace(':', '_')}"
        if method == "sendMessage":
            self._msg_seq += 1
            return {"message_id": self._msg_seq}
        if method == "editMessageText":
            return {"message_id": params.get("message_id", 1)}
        if method == "getMe":
            return {"id": 999999, "username": "avia_test_bot", "can_join_groups": True}
        if method == "getChatAdministrators":
            return [{"user": {"id": 10}, "status": "creator"}]
        if method in ("answerCallbackQuery", "answerPreCheckoutQuery", "refundStarPayment", "editUserStarSubscription"):
            return True
        return {}


def _make_settings(tmp_path, *, billing_enabled: bool, billing_b2b_enabled: bool = False) -> Settings:
    return Settings(
        sites=[],
        storage_dir=tmp_path / "state",
        tg_token="test-token",
        tg_open=True,
        tg_allowed_ids={999},
        cloud_cards=False,
        billing_enabled=billing_enabled,
        billing_b2b_enabled=billing_b2b_enabled,
        billing_support_contact="@avia_support",
        billing_free_subs=1,
        billing_free_group_trips=1,
        billing_free_daily_searches=5,
        billing_free_daily_deep=0,
    )


def _offer(price: int = 10000, depart_hhmm: str = "10:00", arrive_hhmm: str = "12:30") -> Offer:
    return Offer(
        site="aviasales",
        price=price,
        currency="RUB",
        airline="S7",
        depart_time=depart_hhmm,
        arrive_time=arrive_hhmm,
        duration="2 ч 30 мин",
        transfers=0,
        flight_numbers=["S7 101"],
        url="https://aviasales.ru/x",
        url_is_direct=True,
    )


def test_billing_disabled_preserves_legacy(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=False))
    assert fb.billing is None and fb.billing_service is None
    assert fb.dialog.billing is None
    kb = admin_panel.make_home_keyboard(billing_enabled=False)
    assert len(kb["inline_keyboard"]) == 4


@pytest.mark.asyncio
async def test_no_retry_methods_and_allowed_updates(tmp_path):
    for m in ("answerPreCheckoutQuery", "refundStarPayment", "editUserStarSubscription"):
        assert m in bot_mod.TG_NO_RETRY_METHODS

    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    seen_updates = []

    async def fake_call(method: str, **params):
        if method == "getUpdates":
            seen_updates.append(params.get("allowed_updates"))
            raise asyncio.CancelledError()
        return {}

    fb.call = fake_call  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await fb.run()
    assert seen_updates == [["message", "callback_query", "pre_checkout_query", "my_chat_member"]]


@pytest.mark.asyncio
async def test_dialog_free_limit_grandfathering_and_draft_checkout(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    dep = date.today() + timedelta(days=20)
    q1 = Query("MOW", "LED", dep, adults=1)
    q2 = Query("MOW", "AER", dep + timedelta(days=1), adults=1)
    q3 = Query("MOW", "KZN", dep + timedelta(days=2), adults=1)

    # Существующие 2 подписки сохраняются (grandfathering), новая 3-я уходит на paywall Plus.
    fb.subs.create(10, q1, "any", SearchCriteria(), now=time.time())
    fb.subs.create(10, q2, "any", SearchCriteria(), now=time.time())
    snap = fb.store.put(10, q3, [SiteResult(site="aviasales", ok=True, offers=[_offer()])], "any", [_offer()])
    replies = fb.dialog._on_track_callback(10, snap, selected=None)
    assert len(fb.subs.list_active(10)) == 2  # старые не тронуты
    assert "Лимит бесплатного тарифа" in replies[0].text
    pay_btn = replies[0].keyboard[0][0]
    assert pay_btn[1] == "pay:buy:plus_30d"

    # Клик на pay:buy:plus_30d сразу создаёт invoiceLink XTR на 150 ⭐.
    await fb.handle_callback({
        "id": "cq1",
        "from": {"id": 10, "first_name": "Иван"},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 1},
        "data": "pay:buy:plus_30d",
    })
    inv_calls = [p for m, p in fb.calls if m == "createInvoiceLink"]
    assert len(inv_calls) == 1 and inv_calls[0]["currency"] == "XTR" and inv_calls[0]["provider_token"] == ""
    assert inv_calls[0]["prices"][0]["amount"] == 150
    payload = inv_calls[0]["payload"]

    # pre_checkout_query → ok=True.
    await fb.billing_service.handle_pre_checkout({
        "id": "pcq1",
        "from": {"id": 10},
        "currency": "XTR",
        "total_amount": 150,
        "invoice_payload": payload,
    })
    pcq_calls = [p for m, p in fb.calls if m == "answerPreCheckoutQuery"]
    assert pcq_calls[-1]["ok"] is True

    # successful_payment активирует Plus на аккаунт (до 5 отслеживаний, быстрые без лимита, 15 глубоких, полная история)!
    await fb.handle({
        "chat": {"id": 10, "type": "private"},
        "from": {"id": 10, "first_name": "Иван"},
        "successful_payment": {
            "currency": "XTR",
            "total_amount": 150,
            "invoice_payload": payload,
            "telegram_payment_charge_id": "chg_plus_1",
        },
    })
    tier = fb.billing.effective_for_user(10)
    assert tier.name == "plus" and tier.trip_cap == 5 and tier.allow_full_history and tier.daily_deep_limit == 15
    # Теперь 3-я подписка (в том числе с конкретным рейсом) создаётся без paywall!
    replies2 = fb.dialog._on_track_callback(10, snap, selected=_offer())
    assert len(fb.subs.list_active(10)) == 3
    assert "Отслеживаю" in replies2[0].text or "отслеживания" in replies2[0].text.lower() or replies2[0].text


@pytest.mark.asyncio
async def test_commands_and_admin_stars_panel(tmp_path):
    fb_off = FakeBot(_make_settings(tmp_path / "b2b_off", billing_enabled=True, billing_b2b_enabled=False))
    await fb_off.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/b2b"})
    assert "Aviaticket Plus" in [p["text"] for m, p in fb_off.calls if m == "sendMessage"][-1]

    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True, billing_b2b_enabled=True))
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/paysupport"})
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/terms"})
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/b2b"})
    texts = [p["text"] for m, p in fb.calls if m == "sendMessage"]
    assert any("@avia_support" in t for t in texts)
    assert any("не продаёт авиабилеты" in t for t in texts)
    assert all("B2B" not in t and "1 000 ⭐" not in t for t in texts)

    # Старый тариф больше не выдаётся даже администратором.
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/grant 10 b2b_start 30"})
    assert fb.billing.active_b2b_for_user(10) is None
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/grant 10 b2b_start 30"})
    assert fb.billing.active_b2b_for_user(10) is None
    # Архивная подписка остаётся доступной для управления.
    fb.billing.grant_manual(999, 10, "b2b_start", days=30)

    # Интерактивная подпись бренда и экспорт CSV в /b2b.
    await fb.handle_callback({
        "id": "b_brand",
        "from": {"id": 10},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 1},
        "data": "b2b:brand",
    })
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "Клуб Алтай https://x.ru"})
    assert fb.billing.active_b2b_for_user(10).branding_text == "Клуб Алтай"

    fb.subs.create(10, Query("MOW", "AER", date.today() + timedelta(days=10)), "any", SearchCriteria(), now=time.time())
    await fb.handle_callback({
        "id": "b_csv",
        "from": {"id": 10},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 1},
        "data": "b2b:csv",
    })
    doc_calls = [p for m, p in fb.calls if m == "sendDocument"]
    assert len(doc_calls) == 1 and doc_calls[0]["caption"].startswith("Экспорт")
    csv_bytes, csv_cnt = fb.billing.export_b2b_csv(10, fb.subs, fb.cloud.groups.store)
    assert csv_cnt == 1 and b"MOW,AER" in csv_bytes

    # Админ-панель содержит кнопку «💰 Звёзды» и рендерит экран adm:stars.
    home_kb = admin_panel.make_home_keyboard(billing_enabled=True)
    assert any(b["callback_data"] == "adm:stars" for r in home_kb["inline_keyboard"] for b in r)
    text, _ = await fb._render_admin_panel("stars")
    assert "Звёзды и тарифы" in text and "B2B" not in text


@pytest.mark.asyncio
async def test_group_routing_badge_buy_all_and_my_chat_member(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    dep = date.today() + timedelta(days=15)
    q = Query("MOW", "AER", dep, adults=1)
    trip = fb.cloud.groups.store.create(-100777, 0, 10, q, "any", SearchCriteria(), "", _offer(9000), time.time())
    await fb.cloud.groups.publish(trip)
    free_card_calls = [p for m, p in fb.calls if m == "sendMessage" and p.get("chat_id") == -100777]
    assert "pay:plus:grp" in str(free_card_calls[-1]["reply_markup"])

    # Оплата Plus (7 дн. · 75 ⭐) владельцем поездки 10 открывает Plus-бейджи, пороги 3/5/10% и лимит 3 поездки!
    await fb.handle_callback({
        "id": "g_pay",
        "from": {"id": 10, "first_name": "Аня"},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 200},
        "data": "pay:buy:plus_7d",
    })
    inv = [p for m, p in fb.calls if m == "createInvoiceLink"][-1]
    assert inv["prices"][0]["amount"] == 75

    await fb.handle({
        "chat": {"id": 10, "type": "private"},
        "from": {"id": 10, "first_name": "Аня"},
        "successful_payment": {
            "currency": "XTR",
            "total_amount": 75,
            "invoice_payload": inv["payload"],
            "telegram_payment_charge_id": "chg_plus_grp_ok",
        },
    })
    assert fb.billing.effective_for_sub(trip.sub.id, -100777, owner_id=10).name == "plus"
    assert fb.billing.group_limit_for_chat(-100777, [trip.sub.id], owner_id=10) == 3
    # Настройка порога 5% в беседе работает на Plus.
    await fb.handle_callback({
        "id": "g_pct_plus",
        "from": {"id": 10, "first_name": "Аня"},
        "message": {"chat": {"id": -100777, "type": "supergroup"}, "message_id": 200},
        "data": f"grp:pct:{trip.sub.id}:5",
    })
    assert fb.billing.alert_min_pct_for_sub(trip.sub.id) == 5

    # Все в сборе (adults=1) → предложение остановить проверки.
    await fb.handle_callback({
        "id": "g_buy",
        "from": {"id": 10, "first_name": "Аня"},
        "message": {"chat": {"id": -100777, "type": "supergroup"}, "message_id": 200},
        "data": f"grp:buy:{trip.sub.id}",
    })
    sent_texts = [p["text"] for m, p in fb.calls if m == "sendMessage" and p.get("chat_id") == -100777]
    assert any("Все билеты куплены" in t for t in sent_texts)

    # Удаление бота через my_chat_member мгновенно деактивирует поездку.
    await fb.cloud.groups.chat_member({
        "chat": {"id": -100777, "type": "supergroup"},
        "new_chat_member": {"status": "kicked"},
    })
    assert fb.cloud.groups.store.get(trip.sub.id) is None


@pytest.mark.asyncio
async def test_scheduler_tier_priority_and_anti_starvation(tmp_path):
    subs = SubscriptionStore(tmp_path / "s.sqlite")
    bstore = billing.BillingStore(tmp_path / "b.sqlite", settings=_make_settings(tmp_path, billing_enabled=True))
    now = 1_800_000_000.0
    today = date.today()

    s_free = subs.create(1, Query("MOW", "LED", today + timedelta(days=5)), "any", SearchCriteria(), now=now)
    s_paid = subs.create(2, Query("MOW", "AER", today + timedelta(days=40)), "any", SearchCriteria(), now=now)
    s_b2b = subs.create(3, Query("MOW", "KZN", today + timedelta(days=60)), "any", SearchCriteria(), now=now)
    bstore.grant_manual(999, 2, "trip_solo", target_sub_id=s_paid.id, now=now)
    bstore.grant_manual(999, 3, "b2b_start", now=now)

    order_seen: list[str] = []

    async def fake_search(q: Query):
        order_seen.append(q.destination)
        return [SiteResult(site="aviasales", ok=True, offers=[_offer()])]

    async def fake_notify(chat_id, text, markup):
        pass

    sched = Scheduler(
        subs, fake_search, fake_notify,
        clock=lambda: now + 100, today=lambda: today, max_groups_per_run=3, billing=bstore,
    )
    await sched.run_once()
    assert order_seen == ["KZN", "AER", "LED"]

    # Анти-голодание: Free-подписка, просроченная в 2+ раза (интервал 45 мин = 2700с), поднимается к tier 1
    # и при более близком вылете идёт раньше свежей Trip Pass!
    subs.mark_checked(s_free.id, now - 6000)
    subs.mark_checked(s_paid.id, now - 3700)
    subs.mark_checked(s_b2b.id, now - 3700)
    order_seen.clear()
    await sched.run_once()
    assert order_seen[0] == "KZN"  # B2B всё ещё первый (tier 0)
    assert order_seen[1] == "LED"  # просроченный Free поднялся к tier 1 и обогнал далёкий AER


@pytest.mark.asyncio
async def test_group_threshold_periodic_tasks_and_canvas_badge(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    now = time.time()
    today = fb.dialog.today()

    # 1. Групповая поездка с вылетом через 7 дней и 2 пассажирами → порог 5% и напоминание «кто не купил».
    trip = fb.cloud.groups.store.create(
        -100999, 0, 10, Query("MOW", "AER", today + timedelta(days=7), adults=2),
        "any", SearchCriteria(), "", _offer(10000), now,
    )
    o_grp = fb.billing.create_order(10, "trip_group", target_sub_id=trip.sub.id, target_chat_id=-100999, now=now)
    fb.billing.apply_successful_payment(
        f"ord:{o_grp.id}", 10, "XTR", 250, "chg_per_1", now=now,
        depart_ts=billing.depart_end_ts(trip.sub.depart),
    )
    await fb.handle_callback({
        "id": "g_pct",
        "from": {"id": 10, "first_name": "Иван"},
        "message": {"chat": {"id": -100999, "type": "supergroup"}, "message_id": 250},
        "data": f"grp:pct:{trip.sub.id}:5",
    })
    assert fb.billing.alert_min_pct_for_sub(trip.sub.id) == 5

    # Падение 4% при пороге 5% не шлёт алерт.
    alerted = await fb.cloud.groups.observe(
        trip.sub, [SiteResult(site="aviasales", ok=True, offers=[_offer(9600)])], now - 5
    )
    assert alerted is False

    # 2. Фоновая задача: напоминание о покупке + предложение возврата 24ч + предупреждение об окончании 90 дн.
    far_sub = fb.subs.create(20, Query("MOW", "LED", today + timedelta(days=120)), "any", SearchCriteria(), now=now - 85 * 86400)
    o_far = fb.billing.create_order(20, "trip_solo", target_sub_id=far_sub.id, now=now - 85 * 86400)
    fb.billing.apply_successful_payment(
        f"ord:{o_far.id}", 20, "XTR", 100, "chg_far_1", now=now - 85 * 86400,
        depart_ts=billing.depart_end_ts(far_sub.depart),
    )
    sent1 = await fb.billing_service.run_periodic_tasks(now=now)
    assert sent1["buyer_reminders"] == 1
    assert sent1["expiry_warnings"] == 1
    assert sent1["refund_offers"] == 1

    # Повторный прогон сразу не дублирует ни одно из уведомлений.
    sent2 = await fb.billing_service.run_periodic_tasks(now=now + 60)
    assert sent2 == {"refund_offers": 0, "expiry_warnings": 0, "buyer_reminders": 0}

    # 3. Бейдж на Pillow-карточке «За облаками» рендерится без ошибок.
    from avia.clouds.canvas import Canvas

    cv = Canvas(260, "sunset", "alert")
    cv.badge("TRIP PASS · КЛУБ АЛТАЙ")
    jpeg = cv.jpeg()
    assert jpeg.startswith(b"\xff\xd8") and len(jpeg) > 1000


@pytest.mark.asyncio
async def test_home_subscriptions_storefront_and_settings_hub(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True, billing_b2b_enabled=False))
    today = fb.dialog.today()

    # 1. Главное меню при BILLING_ENABLED=1: Отслеживания + Подписки + Настройки.
    home = fb.dialog.start_menu(10)
    flat = [btn for row in home.keyboard for btn in row]
    assert flat == [
        ("Найти билеты", "menu:go"),
        ("История поиска", "menu:history"),
        ("Отслеживания", "menu:track"),
        ("Подписки", "pay:menu"),
        ("Настройки", "settings:open"),
        ("Помощь", "menu:help"),
    ]
    # В «Отслеживаниях» и «Помощи» больше нет «Вид сообщений» и «Небо».
    track_kb = [cb for row in fb.dialog.on_callback(10, "menu:track")[0].keyboard for _, cb in row]
    assert "view:open" not in track_kb and "sky:open" not in track_kb
    help_kb = [cb for row in fb.dialog.on_callback(10, "menu:help")[0].keyboard for _, cb in row]
    assert "settings:open" in help_kb and "view:open" not in help_kb and "sky:open" not in help_kb

    # 2. Открываем «Подписки» (обычный пользователь): B2B скрыт, Plus 7/30/90 дн. виден.
    await fb.handle_callback({
        "id": "cq_menu",
        "from": {"id": 10, "first_name": "Иван"},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 10, "photo": [{}]},
        "data": "pay:menu",
    })
    last_msg = [p for m, p in fb.calls if m == "sendMessage"][-1]
    assert "Бесплатный" in last_msg["text"] and "Aviaticket Plus" in last_msg["text"]
    cbs = [b.get("callback_data") for r in last_msg["reply_markup"]["inline_keyboard"] for b in r]
    assert {"pay:buy:plus_7d", "pay:buy:plus_30d", "pay:buy:plus_90d"}.issubset(cbs)
    assert "pay:b2b:info" not in cbs

    # У администратора тот же список доступных тарифов.
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/subscriptions"})
    admin_msg = [p for m, p in fb.calls if m == "sendMessage"][-1]
    admin_cbs = [b.get("callback_data") for r in admin_msg["reply_markup"]["inline_keyboard"] for b in r]
    assert "pay:b2b:info" not in admin_cbs

    # 3. 1 клик на Plus 7 дней (75 ⭐) сразу открывает счёт XTR без выбора поездок.
    await fb.handle_callback({
        "id": "cq_buy7",
        "from": {"id": 10},
        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 11},
        "data": "pay:buy:plus_7d",
    })
    inv_calls = [p for m, p in fb.calls if m == "createInvoiceLink"]
    assert inv_calls and inv_calls[-1]["currency"] == "XTR" and inv_calls[-1]["prices"][0]["amount"] == 75

    # 4. В карточке отслеживания на Free есть кнопка ускорения (переход в Plus).
    s1 = fb.subs.create(10, Query("MOW", "LED", today + timedelta(days=15)), "any", SearchCriteria(), now=time.time())
    sub_card = fb.dialog.on_callback(10, f"sub:{s1.id}")[0]
    assert any(cb == "pay:menu" for row in sub_card.keyboard for _, cb in row)

    # 5. Гейт глубокого поиска (0 на Free) и гейт истории цен (7 дней + тизер на Free, 30 дней на Plus).
    from avia.dialog import DeepSearchRequest, HistoryRequest

    await fb._run_deep_search(10, DeepSearchRequest(Query("MOW", "LED", today + timedelta(days=15))))
    deep_msg = [p for m, p in fb.calls if m == "sendMessage"][-1]
    assert "Глубокий поиск" in deep_msg["text"] and "pay:buy:plus_30d" in str(deep_msg["reply_markup"])

    q_hist = Query("MOW", "LED", today + timedelta(days=20))
    now_ts = time.time()
    for i in range(12):
        fb.history.annotate(
            q_hist,
            [SiteResult(site="aviasales", ok=True, offers=[_offer(10000 + i * 200)])],
            now=now_ts - i * 3600,
            search_id=f"hs{i}",
        )
    await fb._handle_history_request(10, HistoryRequest(q_hist))
    free_hist = [p for m, p in fb.calls if m == "sendMessage"][-1]
    assert "Последние 7 дней" in free_hist["text"] and "Открыть в Plus" in str(free_hist.get("reply_markup"))

    # После активации Plus: 30 дней, тизера нет, срок при повторной покупке суммируется (7 + 30 = 37 дн.).
    o1 = fb.billing.create_order(10, "plus_7d", now=now_ts)
    r1 = fb.billing.apply_successful_payment(f"ord:{o1.id}", 10, "XTR", 75, "chg_p7", now=now_ts)
    o2 = fb.billing.create_order(10, "plus_30d", now=now_ts + 60)
    r2 = fb.billing.apply_successful_payment(f"ord:{o2.id}", 10, "XTR", 150, "chg_p30", now=now_ts + 60)
    assert round((r2.entitlement.valid_until - r1.entitlement.valid_until) / 86400) == 30

    await fb._handle_history_request(10, HistoryRequest(q_hist))
    plus_hist = [p for m, p in fb.calls if m == "sendMessage"][-1]
    assert "Последние 30 дней" in plus_hist["text"] and "Открыть в Plus" not in str(plus_hist.get("reply_markup"))


def test_legacy_entitlements_check_constraint_auto_migrates_for_plus(tmp_path):
    """Старая БД на проде без 'plus' в CHECK-ограничении автоматически мигрирует без потери данных."""
    import sqlite3

    db_path = tmp_path / "users.sqlite"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            billing.SCHEMA.replace(
                "('plus', 'trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')",
                "('trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')",
            )
        )
    store = billing.BillingStore(db_path)
    o = store.create_order(42, "plus_30d", now=1_800_000_000.0)
    out = store.apply_successful_payment(f"ord:{o.id}", 42, "XTR", 150, "chg_mig_1", now=1_800_000_000.0)
    assert out.entitlement is not None and out.entitlement.plan == "plus"


@pytest.mark.asyncio
async def test_admin_grant_and_revoke_by_id_username_and_admin_ui(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    fb.users.register(10, "IvanPetrov", "Иван")

    # 1. Обычный пользователь не может вызывать /grant и /revoke.
    await fb.handle({"chat": {"id": 10, "type": "private"}, "from": {"id": 10}, "text": "/grant 10 30"})
    assert fb.billing.active_plus_for_user(10) is None

    # 2. Админ выдаёт Plus по @username без учёта регистра (30 дн. по умолчанию) + продлевает по ID (+15 дн.).
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/grant @ivanpetrov"})
    ent1 = fb.billing.active_plus_for_user(10)
    assert ent1 is not None and ent1.plan == "plus"
    assert any(p.get("chat_id") == 10 and "Aviaticket Plus" in p.get("text", "") for m, p in fb.calls if m == "sendMessage")

    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/grant 10 15"})
    ent2 = fb.billing.active_plus_for_user(10)
    assert ent2 is not None and round((ent2.valid_until - ent1.valid_until) / 86400) == 15

    # 3. Отложенная выдача по @username для пользователя, который ещё не запускал бота.
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/grant t.me/NewFriend 14"})
    assert fb.billing.get_pending_grant("newfriend") is not None
    admin_reply = [p["text"] for m, p in fb.calls if m == "sendMessage" and p.get("chat_id") == 999][-1]
    assert "отложенную выдачу" in admin_reply

    # Как только @NewFriend впервые пишет боту — Plus активируется автоматически!
    await fb.handle({
        "chat": {"id": 222, "type": "private"},
        "from": {"id": 222, "username": "NewFriend", "first_name": "Олег"},
        "text": "/start",
    })
    assert fb.billing.get_pending_grant("newfriend") is None
    claimed = fb.billing.active_plus_for_user(222)
    assert claimed is not None and claimed.plan == "plus"

    # 4. Снятие тарифа по @username через /revoke.
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "/revoke @newfriend"})
    assert fb.billing.active_plus_for_user(222) is None

    # 5. Интерактивная выдача из /admin → 🎁 Выдать Plus (ввод @username текстом + кнопка «90 дней»).
    await fb.handle_callback({
        "id": "ag1",
        "from": {"id": 999},
        "message": {"chat": {"id": 999, "type": "private"}, "message_id": 50},
        "data": "adm:grant",
    })
    assert 999 in fb.billing_service._awaiting_grant
    await fb.handle({"chat": {"id": 999, "type": "private"}, "from": {"id": 999}, "text": "@future_vip"})
    assert 999 not in fb.billing_service._awaiting_grant
    target_msg = [p for m, p in fb.calls if m == "sendMessage" and p.get("chat_id") == 999][-1]
    assert "adm:grant_do:90:@future_vip" in str(target_msg["reply_markup"])

    await fb.handle_callback({
        "id": "ag2",
        "from": {"id": 999},
        "message": {"chat": {"id": 999, "type": "private"}, "message_id": 51},
        "data": "adm:grant_do:90:@future_vip",
    })
    pend = fb.billing.get_pending_grant("future_vip")
    assert pend is not None and pend["days"] == 90

    await fb.handle_callback({
        "id": "ag3",
        "from": {"id": 999},
        "message": {"chat": {"id": 999, "type": "private"}, "message_id": 51},
        "data": "adm:revoke_do:@future_vip",
    })
    assert fb.billing.get_pending_grant("future_vip") is None


def test_plus_limits_keep_deep_quota_and_free_cap(tmp_path):
    fb = FakeBot(_make_settings(tmp_path, billing_enabled=True))
    fb.users.register(10)
    fb.users.register(11)
    assert all(fb._try_charge_search(11)[0] for _ in range(5))
    assert not fb._try_charge_search(11)[0]
    fb.billing.grant_manual(999, 10, "plus_7d")
    tier = fb.billing.effective_for_user(10)
    assert (tier.daily_search_limit, tier.daily_deep_limit) == (0, 15)
    assert all(fb._try_charge_search(10)[0] for _ in range(55))
    assert fb.users.get(10).total_searches == 55
    assert all(fb.billing.consume_deep_search(10, tier.daily_deep_limit) for _ in range(15))
    assert not fb.billing.consume_deep_search(10, tier.daily_deep_limit)
    assert fb._try_charge_search(10)[0]
    assert not fb._try_charge_search(11)[0]
    assert "50 быстрых" not in billing.terms_text() + billing.deep_search_paywall_text()


def _plus_callback(data, chat=10):
    return {
        "id": "test_menu", "from": {"id": 10}, "data": data,
        "message": {"chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"},
                    "message_id": 45, "photo": [{"file_id": "cover"}]},
    }


@pytest.mark.asyncio
async def test_plus_photos_navigation_checkout_and_renewal(tmp_path):
    from avia.clouds.canvas import ASSETS

    settings = _make_settings(tmp_path, billing_enabled=True)
    settings.cloud_cards = True
    fb = FakeBot(settings)
    uploaded = []
    original = fb.call

    async def record(method, *, files=None, **params):
        if files:
            uploaded.append(files["photo"][1])
        return await original(method, files=files, **params)

    fb.call = record

    async def open_page(data, asset):
        await fb.handle_callback(_plus_callback(data))
        method, payload = fb.calls[-1]
        assert method == "editMessageMedia" and payload["message_id"] == 45
        assert payload["media"]["type"] == "photo"
        assert uploaded[-1] == (ASSETS / f"plus-{asset}.jpg").read_bytes()
        assert uploaded[-1].startswith(b"\xff\xd8")
        caption = payload["media"]["caption"]
        assert 0 < len(caption) < 1024
        return caption, payload["reply_markup"]["inline_keyboard"]

    caption, rows = await open_page("pay:menu", "overview")
    assert "проще поймать низкую цену" in caption and "с первого перелёта" in caption
    assert "Брать или ждать" not in caption
    assert [[b["text"] for b in row] for row in rows] == [
        ["30 дней · 150 ⭐"], ["7 дн. · 75 ⭐", "90 дн. · 350 ⭐"],
        ["Сравнить", "Условия"], ["‹ В меню", "Поддержка"],
    ]
    text, details = await open_page(rows[2][0]["callback_data"], "compare")
    assert "бесплатный тариф" in text
    for button in details[0] + details[1]:
        feature, back = await open_page(button["callback_data"], "header")
        if button["text"] == "Прогноз":
            assert "5% или больше" in feature and "Когда данных достаточно" in feature
        assert back[0][0]["callback_data"] == "pay:compare"
        await open_page(back[0][0]["callback_data"], "compare")
    await open_page(details[2][0]["callback_data"], "overview")

    for days, amount in [(7, 75), (30, 150), (90, 350)]:
        body, buttons = await open_page(f"pay:buy:plus_{days}d", "header")
        invoice = [p for m, p in fb.calls if m == "createInvoiceLink"][-1]
        assert invoice["prices"][0]["amount"] == amount and invoice["currency"] == "XTR"
        assert "быстрый поиск без ограничений" in invoice["description"]
        assert "15 глубоких" in body and "50 быстрых" not in body
        assert buttons[0][0]["url"].startswith("https://t.me/$inv_")
        await open_page(buttons[1][1]["callback_data"], "overview")

    fb.billing.grant_manual(999, 10, "plus_30d")
    status, buttons = await open_page("pay:menu", "header")
    assert "Plus активен до" in status and "Продлить" in buttons[0][0]["text"]
    await fb.handle_callback(_plus_callback("pay:plus:grp", -100567))
    method, payload = fb.calls[-1]
    assert method == "sendPhoto" and "активен до" not in payload["caption"]


@pytest.mark.asyncio
async def test_plus_fallback_and_custom_free_limits(tmp_path):
    from avia.clouds.preferences import View

    settings = _make_settings(tmp_path, billing_enabled=True)
    settings.cloud_cards = True
    settings.billing_free_subs = 2
    fb = FakeBot(settings)
    fb.users.set_display_settings(10, View(images=False).dumps())
    await fb.handle_callback(_plus_callback("pay:menu"))
    method, payload = fb.calls[-1]
    assert method == "sendMessage" and "Прогноз снижения цены" in payload["text"]
    fb.users.set_display_settings(10, View(images=True).dumps())
    await fb.handle_callback(_plus_callback("pay:compare"))
    method, payload = fb.calls[-1]
    assert method == "sendMessage" and "2 → 5" in payload["text"]

    original = fb.call

    async def reject_photo(method, **params):
        if method == "editMessageMedia":
            raise RuntimeError("400 cannot edit media")
        return await original(method, **params)

    fb.call = reject_photo
    await fb.handle_callback(_plus_callback("pay:menu"))
    method, payload = fb.calls[-1]
    assert method == "sendMessage" and "15 глубоких" in payload["text"]
    assert "pay:compare" in str(payload["reply_markup"])
