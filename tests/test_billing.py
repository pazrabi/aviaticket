"""Юнит-тесты биллинга Telegram Stars (billing.py) и миграции/отката statedb (v3)."""
from __future__ import annotations

from datetime import date, timedelta
import sqlite3
import time

import pytest

from avia import billing, statedb
from avia.config import Settings
from tests.legacy_db_fixtures import build_legacy_state


def _settings(**kw) -> Settings:
    defaults = dict(
        sites=[],
        billing_enabled=True,
        billing_free_subs=1,
        billing_free_group_trips=1,
        billing_free_daily_searches=15,
        billing_free_daily_deep=1,
        billing_b2b_start_cap=2,
        billing_b2b_pro_cap=1,
        billing_capacity_stop_pct=75.0,
        tg_allowed_ids={999},
    )
    defaults.update(kw)
    return Settings(**defaults)


def test_sku_catalog_matches_telegram_limits():
    for sku, spec in billing.SKU_CATALOG.items():
        assert spec.sku == sku
        assert spec.stars > 0
        assert 1 <= len(spec.title) <= 32
        assert 1 <= len(spec.description) <= 255
        assert 1 <= len(spec.label) <= 64
        if spec.plan.startswith("b2b_"):
            assert spec.subscription_period == billing.SUBSCRIPTION_PERIOD_30D
        else:
            assert spec.subscription_period is None


def test_statedb_migration_v3_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_SINGLE", "1")
    statedb.forget_ready()
    d = tmp_path / "state"
    build_legacy_state(d)
    path = statedb.ensure_single_db(d)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("payment_orders", "entitlements", "daily_quotas", "b2b_waitlist", "billing_audit"):
        assert t in tables

    store = billing.BillingStore(path, settings=_settings())
    order = store.create_order(101, "trip_solo", target_sub_id=7, now=1000.0)
    assert order.stars_amount == 100

    report = statedb.export_legacy(d)
    assert report["users"]["payment_orders"] == 1
    with sqlite3.connect(d / "users.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 1


def test_trip_solo_payment_idempotency_and_mismatch(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = 1_800_000_000.0
    dep_ts = now + 20 * 86400

    order = store.create_order(10, "trip_solo", target_sub_id=55, now=now)
    ok, err = store.validate_pre_checkout(f"ord:{order.id}", 10, "XTR", 100, now + 10)
    assert ok and err == ""

    bad_ok, bad_err = store.validate_pre_checkout(f"ord:{order.id}", 10, "USD", 100, now + 10)
    assert not bad_ok and "звёзды не списаны" in bad_err

    bad_amt, _ = store.validate_pre_checkout(f"ord:{order.id}", 10, "XTR", 99, now + 10)
    assert not bad_amt

    out1 = store.apply_successful_payment(
        f"ord:{order.id}", 10, "XTR", 100, "chg_1", "prov_1", now + 20, depart_ts=dep_ts
    )
    assert not out1.already_processed and not out1.needs_refund
    assert out1.entitlement is not None
    assert out1.entitlement.plan == "trip_solo"
    assert out1.entitlement.valid_until == dep_ts
    assert out1.entitlement.deep_credits == 5

    # Повторный webhook/update с тем же charge_id — строгая идемпотентность.
    out2 = store.apply_successful_payment(
        f"ord:{order.id}", 10, "XTR", 100, "chg_1", "prov_1", now + 30, depart_ts=dep_ts
    )
    assert out2.already_processed and not out2.needs_refund
    assert out2.entitlement.id == out1.entitlement.id

    tier = store.effective_for_sub(55, 10, now=now + 40)
    assert tier.name == "trip_solo" and tier.rank == 1 and tier.allow_flight_filter


def test_group_trip_double_payment_race(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = 1_800_000_000.0
    o1 = store.create_order(1, "trip_group", target_sub_id=77, target_chat_id=-1001, now=now)
    o2 = store.create_order(2, "trip_group", target_sub_id=77, target_chat_id=-1001, now=now + 1)

    res1 = store.apply_successful_payment(f"ord:{o1.id}", 1, "XTR", 250, "chg_g1", now=now + 2)
    assert not res1.needs_refund and res1.entitlement.plan == "trip_group"

    # Второй участник получает отказ в pre_checkout_query...
    ok2, msg2 = store.validate_pre_checkout(f"ord:{o2.id}", 2, "XTR", 250, now + 3)
    assert not ok2 and "другой участник" in msg2

    # ...а если всё же проскочил в successful_payment — ставится флаг автовозврата.
    res2 = store.apply_successful_payment(f"ord:{o2.id}", 2, "XTR", 250, "chg_g2", now=now + 4)
    assert res2.needs_refund and res2.reason == "already_paid_by_other"


def test_upgrade_extend_and_refund_revert(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = 1_800_000_000.0
    dep_ts = now + 150 * 86400

    o_solo = store.create_order(10, "trip_solo", target_sub_id=9, now=now)
    r_solo = store.apply_successful_payment(f"ord:{o_solo.id}", 10, "XTR", 100, "c_solo", now=now, depart_ts=dep_ts)
    orig_until = r_solo.entitlement.valid_until
    assert round((orig_until - now) / 86400) == 90

    # Попытка купить полный trip_group поверх trip_solo направляет на апгрейд.
    with pytest.raises(ValueError, match="апгрейд"):
        store.create_order(10, "trip_group", target_sub_id=9, now=now + 5)

    o_up = store.create_order(10, "trip_upgrade", target_sub_id=9, target_chat_id=-1005, now=now + 5)
    r_up = store.apply_successful_payment(f"ord:{o_up.id}", 10, "XTR", 150, "c_up", now=now + 6)
    assert r_up.entitlement.plan == "trip_group"
    assert r_up.entitlement.valid_until == orig_until
    assert r_up.entitlement.deep_credits == 10

    # Продление +30 дней ограничивается датой вылета.
    o_ext = store.create_order(10, "trip_group_ext30", target_sub_id=9, now=now + 10)
    r_ext = store.apply_successful_payment(f"ord:{o_ext.id}", 10, "XTR", 100, "c_ext", now=now + 11, depart_ts=dep_ts)
    assert round((r_ext.entitlement.valid_until - orig_until) / 86400) == 30

    # Возврат апгрейда возвращает trip_solo и списывает добавленные 5 кредитов.
    store.mark_refunded(o_up.id, 999, "manual", now=now + 20)
    reverted = store.active_entitlement_for_sub(9, now + 21)
    assert reverted is not None and reverted.plan == "trip_solo" and reverted.deep_credits == 5


def test_b2b_caps_recurring_branding_migrate_and_refund(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = 1_800_000_000.0

    o_pro1 = store.create_order(100, "b2b_pro", now=now)
    r1 = store.apply_successful_payment(f"ord:{o_pro1.id}", 100, "XTR", 2500, "b_1", now=now)
    assert r1.entitlement.plan == "b2b_pro" and r1.entitlement.trip_cap == 25

    # Стоп-кран (billing_b2b_pro_cap=1): второй новый клиент блокируется.
    with pytest.raises(ValueError, match="заняты"):
        store.create_order(200, "b2b_pro", now=now + 5)

    # Брендирование и санитизация URL / переносов строк.
    clean = store.set_branding(100, "ТурКлуб\nАлтай https://spam.example.com", now=now + 10)
    assert clean == "ТурКлуб Алтай"

    # Подключение беседы и миграция в супергруппу.
    store.attach_b2b_chat(100, -500, now=now + 11)
    store.migrate_chat(-500, -100500, now=now + 12)
    chat_tier = store.effective_for_sub(1, -100500, now=now + 13)
    assert chat_tier.name == "b2b_pro" and chat_tier.branding_text == "ТурКлуб Алтай"
    assert chat_tier.rank == 0

    # Автопродление с тем же payload первого заказа продлевает и user, и дочерний chat.
    r_rec = store.apply_successful_payment(
        f"ord:{o_pro1.id}", 100, "XTR", 2500, "b_2", now=now + 25 * 86400, is_recurring=True
    )
    assert not r_rec.needs_refund
    assert round((r_rec.entitlement.valid_until - r1.entitlement.valid_until) / 86400) == 30
    chat_ent = store.active_b2b_for_chat(-100500, now=now + 26 * 86400)
    assert chat_ent is not None and chat_ent.valid_until == r_rec.entitlement.valid_until

    # Отмена автопродления сохраняет доступ.
    canceled = store.mark_b2b_canceled(100, now=now + 26 * 86400)
    assert canceled is not None and canceled.canceled_at is not None
    assert store.active_b2b_for_user(100, now=now + 27 * 86400) is not None

    # Уникальный лимит маршрутов.
    assert store.check_unique_route_cap(chat_tier, {"A|B"}, "A|B")
    assert not store.check_unique_route_cap(chat_tier, {f"R{i}" for i in range(20)}, "NEW")

    # Возврат последнего заказа B2B снимает доступ с user и дочерних чатов.
    store.mark_refunded(r_rec.order.id, 999, "admin_refund", now=now + 28 * 86400)
    assert store.active_b2b_for_user(100, now=now + 28 * 86400) is None
    assert store.active_b2b_for_chat(-100500, now=now + 28 * 86400) is None


def test_deep_credits_and_24h_refund_guarantee(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = 1_800_000_000.0
    o = store.create_order(42, "trip_solo", target_sub_id=12, now=now)
    store.apply_successful_payment(f"ord:{o.id}", 42, "XTR", 100, "dc_1", now=now)

    # 1 бесплатный глубокий поиск в сутки + 5 кредитов Trip Pass.
    for _ in range(6):
        assert store.consume_deep_search(42, 1, sub_ids=(12,), now=now + 10)
    assert not store.consume_deep_search(42, 1, sub_ids=(12,), now=now + 10)

    # 0 успешных сборов < 24ч → возврат ещё не предлагается.
    assert not store.record_check_result(12, False, now + 3600)
    # 0 успешных сборов >= 24ч → один раз возвращается True.
    assert store.record_check_result(12, False, now + 86401)
    assert not store.record_check_result(12, False, now + 90000)

    # Для второй поездки после 1 успешного сбора гарантия закрыта.
    o2 = store.create_order(42, "trip_solo", target_sub_id=13, now=now)
    store.apply_successful_payment(f"ord:{o2.id}", 42, "XTR", 100, "dc_2", now=now)
    assert not store.record_check_result(13, True, now + 1000)
    assert not store.record_check_result(13, False, now + 90000)


def test_stats_summary_hold_and_goals(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = time.time()
    o_old = store.create_order(1, "b2b_start", now=now - 25 * 86400)
    store.apply_successful_payment(f"ord:{o_old.id}", 1, "XTR", 1000, "s_old", now=now - 25 * 86400)
    o_new = store.create_order(2, "trip_group", target_sub_id=5, now=now - 2 * 86400)
    store.apply_successful_payment(f"ord:{o_new.id}", 2, "XTR", 250, "s_new", now=now - 2 * 86400)
    store.add_waitlist(77, "b2b_pro", username="tourboss", now=now)

    s = store.stats_summary(
        now=now, checks_day=1200, cap_day=1440, uniq_routes=10, total_routes=20, ff_count=5, sub_count=20
    )
    assert s["avail_stars"] == 1000
    assert s["hold_stars"] == 250
    assert s["rev_30d"] == 1250
    assert s["dedup_pct"] == 50
    assert s["ff_pct"] == 25
    assert s["load_pct"] == 83
    assert s["gate_closed"] is True
    assert s["wl_cnt"] == 1
    assert s["srv_pct"] == 100

    text = billing.format_stars_admin(s)
    assert "1250 ⭐" in text and "ЗАКРЫТ" in text
    assert billing.route_key("MOW", "AER", date.today() + timedelta(days=10), None, 2) == (
        f"MOW|AER|{(date.today() + timedelta(days=10)).isoformat()}||2|RUB"
    )


def test_admin_has_no_limits(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    admin_id = 999
    # Даже если админу вручную выдали Plus на 7 дней, его лимиты остаются безлимитными
    store.grant_manual(admin_id, admin_id, "plus_30d", days=7)

    tier_u = store.effective_for_user(admin_id)
    assert tier_u.daily_search_limit == 0
    assert tier_u.daily_deep_limit >= billing.ADMIN_UNLIMITED
    assert tier_u.trip_cap >= billing.ADMIN_UNLIMITED
    assert tier_u.unique_route_cap >= billing.ADMIN_UNLIMITED
    assert tier_u.chat_cap >= billing.ADMIN_UNLIMITED
    assert tier_u.allow_flight_filter and tier_u.allow_full_history

    tier_s = store.effective_for_sub(1, admin_id, owner_id=admin_id)
    assert tier_s.trip_cap >= billing.ADMIN_UNLIMITED
    assert store.paid_personal_slots(admin_id) >= billing.ADMIN_UNLIMITED
    assert store.group_limit_for_chat(-100500, [], owner_id=admin_id) >= billing.ADMIN_UNLIMITED
    assert store.consume_deep_search(admin_id, 0) is True


def test_forever_plus_grant_and_pending_claim_shows_infinity(tmp_path):
    store = billing.BillingStore(tmp_path / "b.sqlite", settings=_settings())
    now = time.time()

    # 1. Прямая выдача Plus навсегда (days=0)
    ent = store.grant_manual(999, 555, "plus_30d", days=0, now=now)
    assert billing.is_forever_ts(ent.valid_until)
    assert billing._fmt_date(ent.valid_until) == "∞"
    assert billing._fmt_grant_days(0) == "∞ (навсегда)"

    # Повторное продление на 30 дней не сбрасывает и не переполняет вечный срок
    ent2 = store.grant_manual(999, 555, "plus_30d", days=30, now=now + 10)
    assert billing.is_forever_ts(ent2.valid_until)
    assert billing._fmt_date(ent2.valid_until) == "∞"

    # 2. Отложенная выдача навсегда по @username -> после /start активируется до ∞
    pend = store.save_pending_grant(999, "@vip_forever", sku="plus_30d", days=0, now=now)
    assert pend["days"] == 0
    claimed = store.claim_pending_grant(777, "vip_forever", now=now + 60)
    assert claimed is not None
    assert billing.is_forever_ts(claimed.valid_until)
    assert billing._fmt_date(claimed.valid_until) == "∞"

