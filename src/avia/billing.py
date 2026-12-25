"""Биллинг и тарифы Aviaticket в Telegram Stars (XTR).

При BILLING_ENABLED=0 модуль не ограничивает пользователей и не включает оплату.
Таблицы хранятся в общей avia.sqlite (при DB_SINGLE=1) или в базе users (при DB_SINGLE=0).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing, contextmanager
import csv
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timezone
from html import escape
from io import StringIO
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator

log = logging.getLogger("avia.billing")

DAY_SECONDS = 86400.0
INFINITE_PLUS_DAYS = 36500
INFINITE_THRESHOLD_SECONDS = 365 * 20 * DAY_SECONDS


FOREVER_DAYS = 0
FOREVER_VALID_UNTIL = 4102444800.0   # 2100-01-01 00:00:00 UTC — маркер бессрочного Plus (∞)
FOREVER_THRESHOLD_TS = 3786825600.0  # 2090-01-01 00:00:00 UTC
ADMIN_UNLIMITED = 10_000
FOREVER_TOKENS = frozenset({"0", "forever", "навсегда", "бессрочно", "inf", "∞"})
HOLD_SECONDS = 21 * DAY_SECONDS
SUBSCRIPTION_PERIOD_30D = 2592000  # Telegram Bot API: строго 30 дней для XTR
ORDER_PAYLOAD_PREFIX = "ord:"
DEFAULT_STAR_USD = 0.013
DEFAULT_REFUND_RESERVE_PCT = 10.0
SERVER_GOAL_USD = 10.0
PHONE_GOAL_USD = 60.0

FREE_POLL_INTERVALS = (7200, 5400, 2700)      # >30 дн: 120 мин, 8–30 дн: 90 мин, ≤7 дн: 45 мин
STANDARD_POLL_INTERVALS = (3600, 2700, 1800)  # >30 дн: 60 мин, 8–30 дн: 45 мин, ≤7 дн: 30 мин
PRO_POLL_INTERVALS = (2700, 1800, 1200)       # >30 дн: 45 мин, 8–30 дн: 30 мин, ≤7 дн: 20 мин

BILLING_COMMANDS = ("/paysupport", "/terms", "/b2b", "/grant", "/revoke", "/subscriptions", "/plans")
BILLING_PREFIXES = ("pay:", "b2b:")

SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_orders (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id                       INTEGER NOT NULL,
    sku                         TEXT NOT NULL,
    target_sub_id               INTEGER,
    target_chat_id              INTEGER,
    draft_json                  TEXT,
    stars_amount                INTEGER NOT NULL CHECK (stars_amount > 0),
    currency                    TEXT NOT NULL DEFAULT 'XTR' CHECK (currency = 'XTR'),
    subscription_period         INTEGER,
    status                      TEXT NOT NULL DEFAULT 'pending'
                                CHECK (status IN ('pending', 'paid', 'refunded', 'expired', 'failed')),
    telegram_payment_charge_id  TEXT UNIQUE,
    provider_payment_charge_id  TEXT,
    invoice_link                TEXT,
    failure_reason              TEXT,
    created_at                  REAL NOT NULL,
    expires_at                  REAL NOT NULL,
    paid_at                     REAL,
    refunded_at                 REAL
);
CREATE INDEX IF NOT EXISTS ix_orders_user_status ON payment_orders (tg_id, status, created_at);
CREATE INDEX IF NOT EXISTS ix_orders_sub_status  ON payment_orders (target_sub_id, status);
CREATE INDEX IF NOT EXISTS ix_orders_paid_at     ON payment_orders (paid_at) WHERE status = 'paid';

CREATE TABLE IF NOT EXISTS entitlements (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    scope                TEXT NOT NULL CHECK (scope IN ('user', 'sub', 'chat')),
    scope_id             INTEGER NOT NULL,
    plan                 TEXT NOT NULL CHECK (plan IN ('plus', 'trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')),
    payer_id             INTEGER NOT NULL,
    order_id             INTEGER REFERENCES payment_orders(id),
    locked_route_key     TEXT,
    valid_from           REAL NOT NULL,
    valid_until          REAL NOT NULL,
    active               INTEGER NOT NULL DEFAULT 1,
    trip_cap             INTEGER NOT NULL DEFAULT 1,
    unique_route_cap     INTEGER NOT NULL DEFAULT 1,
    chat_cap             INTEGER NOT NULL DEFAULT 0,
    deep_credits         INTEGER NOT NULL DEFAULT 0,
    branding_text        TEXT,
    branding_logo_path   TEXT,
    auto_renew_charge_id TEXT,
    canceled_at          REAL,
    first_ok_check_at    REAL,
    refund_offered_at    REAL,
    expiry_warned_at     REAL,
    alert_min_pct        INTEGER NOT NULL DEFAULT 3,
    last_buyer_reminder_at REAL,
    created_at           REAL NOT NULL,
    updated_at           REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_entitlements_active_scope
    ON entitlements (scope, scope_id)
    WHERE active = 1 AND plan IN ('plus', 'trip_solo', 'trip_group', 'b2b_start', 'b2b_pro');
CREATE INDEX IF NOT EXISTS ix_entitlements_payer ON entitlements (payer_id, active);
CREATE INDEX IF NOT EXISTS ix_entitlements_valid ON entitlements (active, valid_until);

CREATE TABLE IF NOT EXISTS sub_alert_settings (
    sub_id     INTEGER PRIMARY KEY,
    min_pct    INTEGER NOT NULL DEFAULT 3,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_grants (
    username_lower TEXT PRIMARY KEY,
    sku            TEXT NOT NULL,
    days           INTEGER NOT NULL,
    actor_id       INTEGER NOT NULL,
    created_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_quotas (
    tg_id       INTEGER NOT NULL,
    day         TEXT NOT NULL,
    deep_used   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tg_id, day)
);

CREATE TABLE IF NOT EXISTS b2b_waitlist (
    tg_id       INTEGER PRIMARY KEY,
    plan        TEXT NOT NULL CHECK (plan IN ('b2b_start', 'b2b_pro')),
    username    TEXT,
    note        TEXT,
    created_at  REAL NOT NULL,
    notified_at REAL
);

CREATE TABLE IF NOT EXISTS billing_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER,
    ent_id      INTEGER,
    actor_id    INTEGER NOT NULL,
    event       TEXT NOT NULL,
    detail_json TEXT,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_billing_audit_time ON billing_audit (created_at);
"""


@dataclass(frozen=True)
class SkuSpec:
    sku: str
    plan: str
    stars: int
    title: str
    label: str
    description: str
    subscription_period: int | None
    max_days: int
    deep_credits: int
    trip_cap: int
    unique_route_cap: int
    chat_cap: int


SKU_CATALOG: dict[str, SkuSpec] = {
    "plus_7d": SkuSpec(
        sku="plus_7d",
        plan="plus",
        stars=75,
        title="Aviaticket Plus · 7 дней",
        label="Plus на 7 дней",
        description=(
            "Plus на 7 дней без автосписаний: быстрый поиск без ограничений, до 15 глубоких поисков в день, "
            "до 5 отслеживаний, закрепление одного рейса, проверки 30–60 мин, до 3 отслеживаний в беседе, история цен за 30 дней и прогноз при наличии данных."
        ),
        subscription_period=None,
        max_days=7,
        deep_credits=0,
        trip_cap=5,
        unique_route_cap=5,
        chat_cap=3,
    ),
    "plus_30d": SkuSpec(
        sku="plus_30d",
        plan="plus",
        stars=150,
        title="Aviaticket Plus · 30 дней",
        label="Plus на 30 дней",
        description=(
            "Plus на 30 дней без автосписаний: быстрый поиск без ограничений, до 15 глубоких поисков в день, "
            "до 5 отслеживаний, закрепление одного рейса, проверки 30–60 мин, до 3 отслеживаний в беседе, история цен за 30 дней и прогноз при наличии данных."
        ),
        subscription_period=None,
        max_days=30,
        deep_credits=0,
        trip_cap=5,
        unique_route_cap=5,
        chat_cap=3,
    ),
    "plus_90d": SkuSpec(
        sku="plus_90d",
        plan="plus",
        stars=350,
        title="Aviaticket Plus · 90 дней",
        label="Plus на 90 дней",
        description=(
            "Plus на 90 дней без автосписаний: быстрый поиск без ограничений, до 15 глубоких поисков в день, "
            "до 5 отслеживаний, закрепление одного рейса, проверки 30–60 мин, до 3 отслеживаний в беседе, история цен за 30 дней и прогноз при наличии данных."
        ),
        subscription_period=None,
        max_days=90,
        deep_credits=0,
        trip_cap=5,
        unique_route_cap=5,
        chat_cap=3,
    ),
    "trip_solo": SkuSpec(
        sku="trip_solo",
        plan="trip_solo",
        stars=100,
        title="Trip Pass · Личный",
        label="Trip Pass (1 поездка)",
        description=(
            "На 1 поездку до вылета (макс. 90 дн.): 30 поисков/сут, +5 глубоких поисков, "
            "+1 отслеживание, выбор одного нужного вылета (не любого на день) и проверки в 2× чаще (30–60 мин)."
        ),
        subscription_period=None,
        max_days=90,
        deep_credits=5,
        trip_cap=1,
        unique_route_cap=1,
        chat_cap=0,
    ),
    "trip_group": SkuSpec(
        sku="trip_group",
        plan="trip_group",
        stars=250,
        title="Trip Pass · Беседа",
        label="Trip Pass для беседы",
        description=(
            "На 1 поездку в беседе до вылета (макс. 90 дн.): +1 поездка в группе, выбор нужного вылета, "
            "проверки в 2× чаще (30–60 мин), выбор порога 3/5/10% и +10 глубоких поисков."
        ),
        subscription_period=None,
        max_days=90,
        deep_credits=10,
        trip_cap=1,
        unique_route_cap=1,
        chat_cap=1,
    ),
    "trip_upgrade": SkuSpec(
        sku="trip_upgrade",
        plan="trip_group",
        stars=150,
        title="Апгрейд Trip Pass до беседы",
        label="Доплата до беседы",
        description=(
            "Перенос личного Trip Pass (100 ⭐) в беседу: добавляет +5 глубоких поисков "
            "и выбор порога уведомлений 3/5/10% для всех участников."
        ),
        subscription_period=None,
        max_days=0,
        deep_credits=5,
        trip_cap=1,
        unique_route_cap=1,
        chat_cap=1,
    ),
    "trip_solo_ext30": SkuSpec(
        sku="trip_solo_ext30",
        plan="trip_solo",
        stars=50,
        title="Продление Trip Pass (+30 дн.)",
        label="Продление на 30 дней",
        description="Добавляет ещё 30 дней к действию оплаченного личного Trip Pass, но не позже даты вылета.",
        subscription_period=None,
        max_days=30,
        deep_credits=0,
        trip_cap=1,
        unique_route_cap=1,
        chat_cap=0,
    ),
    "trip_group_ext30": SkuSpec(
        sku="trip_group_ext30",
        plan="trip_group",
        stars=100,
        title="Продление беседы (+30 дн.)",
        label="Продление на 30 дней",
        description="Добавляет ещё 30 дней к действию оплаченного группового Trip Pass, но не позже даты вылета.",
        subscription_period=None,
        max_days=30,
        deep_credits=0,
        trip_cap=1,
        unique_route_cap=1,
        chat_cap=1,
    ),
    "b2b_start": SkuSpec(
        sku="b2b_start",
        plan="b2b_start",
        stars=1000,
        title="B2B Старт · 30 дней",
        label="Подписка на 30 дней",
        description=(
            "До 10 активных поездок (уникальных маршрутов), до 5 личных подписок, "
            "конкретный рейс, приоритет, подпись бренда в карточках «За облаками», "
            "/b2b и экспорт CSV. Отмена в /b2b."
        ),
        subscription_period=SUBSCRIPTION_PERIOD_30D,
        max_days=30,
        deep_credits=0,
        trip_cap=10,
        unique_route_cap=10,
        chat_cap=1,
    ),
    "b2b_pro": SkuSpec(
        sku="b2b_pro",
        plan="b2b_pro",
        stars=2500,
        title="B2B Про · 30 дней",
        label="Подписка на 30 дней",
        description=(
            "До 25 активных поездок (до 20 уникальных маршрутов), до 3 бесед или каналов, "
            "наивысший приоритет, логотип и подпись в карточках, черновики постов и CSV. "
            "Отмена в /b2b."
        ),
        subscription_period=SUBSCRIPTION_PERIOD_30D,
        max_days=30,
        deep_credits=0,
        trip_cap=25,
        unique_route_cap=20,
        chat_cap=3,
    ),
}

PLAN_RANK = {
    "b2b_pro": 0,
    "b2b_start": 0,
    "plus": 1,
    "trip_group": 1,
    "trip_solo": 1,
    "free": 2,
}

PLAN_TITLES = {
    "free": "Бесплатный",
    "plus": "Aviaticket Plus",
    "trip_solo": "Trip Pass · Личный",
    "trip_group": "Trip Pass · Беседа",
    "b2b_start": "B2B Старт",
    "b2b_pro": "B2B Про",
}


@dataclass(frozen=True)
class Order:
    id: int
    tg_id: int
    sku: str
    target_sub_id: int | None
    target_chat_id: int | None
    draft_json: str | None
    stars_amount: int
    currency: str
    subscription_period: int | None
    status: str
    telegram_payment_charge_id: str | None
    provider_payment_charge_id: str | None
    invoice_link: str | None
    failure_reason: str | None
    created_at: float
    expires_at: float
    paid_at: float | None
    refunded_at: float | None


@dataclass(frozen=True)
class Entitlement:
    id: int
    scope: str
    scope_id: int
    plan: str
    payer_id: int
    order_id: int | None
    locked_route_key: str | None
    valid_from: float
    valid_until: float
    active: bool
    trip_cap: int
    unique_route_cap: int
    chat_cap: int
    deep_credits: int
    branding_text: str | None
    branding_logo_path: str | None
    auto_renew_charge_id: str | None
    canceled_at: float | None
    first_ok_check_at: float | None
    refund_offered_at: float | None
    expiry_warned_at: float | None
    created_at: float
    updated_at: float
    alert_min_pct: int = 3
    last_buyer_reminder_at: float | None = None


@dataclass(frozen=True)
class EffectiveTier:
    name: str
    rank: int
    allow_flight_filter: bool
    allow_full_history: bool
    allow_price_changes_mode: bool
    allow_buyer_reminders: bool
    allow_anomaly_alerts: bool
    daily_search_limit: int
    daily_deep_limit: int
    poll_intervals: tuple[int, int, int]
    branding_text: str | None = None
    payer_id: int | None = None
    valid_until: float | None = None
    trip_cap: int = 1
    unique_route_cap: int = 1
    chat_cap: int = 0


@dataclass(frozen=True)
class PaymentOutcome:
    order: Order | None
    entitlement: Entitlement | None
    already_processed: bool = False
    needs_refund: bool = False
    reason: str = ""


def route_key(origin: str, destination: str, depart: date, return_date: date | None,
              adults: int, currency: str = "RUB") -> str:
    """Ключ маршрута для фиксации Trip Pass (фильтры багажа/пересадок/времени не входят)."""
    ret = return_date.isoformat() if return_date else ""
    return f"{origin}|{destination}|{depart.isoformat()}|{ret}|{int(adults)}|{currency}"


def depart_end_ts(depart: date) -> float:
    """Конец дня вылета (UTC) — верхняя граница действия Trip Pass."""
    return datetime.combine(depart, dt_time(23, 59, 59), tzinfo=timezone.utc).timestamp()


def sanitize_branding(text: str | None) -> str:
    """Очистка подписи бренда: до 36 печатных символов, без переводов строк и URL-схем."""
    if not text:
        return ""
    cleaned = "".join(" " if ch in "\r\n\t" else ch for ch in str(text) if ch.isprintable() or ch in "\r\n\t").strip()
    cleaned = re.sub(r"https?://\S+", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:36]


def normalize_username(raw: str | None) -> str | None:
    """Нормализует @username или ссылку t.me/username; возвращает имя без '@' или None."""
    if not raw:
        return None
    s = str(raw).strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "@"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
    s = s.strip().lstrip("@").rstrip("/")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", s):
        return None
    return s


def parse_order_id(payload: str | None) -> int | None:
    if not isinstance(payload, str):
        return None
    m = re.fullmatch(r"ord:([1-9][0-9]{0,17})", payload.strip())
    return int(m.group(1)) if m else None


def _day_str(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def is_infinite_until(valid_until: float | None, now: float | None = None) -> bool:
    """True, если срок действия выдан бессрочно (∞)."""
    if valid_until is None:
        return False
    ts = time.time() if now is None else float(now)
    return (float(valid_until) - ts) >= INFINITE_THRESHOLD_SECONDS


def is_forever_ts(ts: float | None) -> bool:
    return ts is not None and float(ts) >= FOREVER_THRESHOLD_TS


def _fmt_date(ts: float | None) -> str:
    if ts is None:
        return "—"
    if is_forever_ts(ts):
        return "∞"
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y")


def _fmt_grant_days(days: int) -> str:
    if int(days) == FOREVER_DAYS:
        return "∞ (навсегда)"
    return f"{int(days)} дн."


def _plus_activated_text(ent: Entitlement, *, granted: bool = False, charge_id: str | None = None) -> str:
    """Единое уведомление пользователю об активации Aviaticket Plus (покупка или выдача админом)."""
    title = escape(PLAN_TITLES.get(ent.plan, ent.plan))
    until = _fmt_date(ent.valid_until)
    if granted:
        header = f"✨ <b>Вам оформлен {title}!</b>\nДействует до <b>{until}</b>."
    else:
        header = f"✅ <b>{title} активирован до {until}!</b>"
    body = (
        f"{header}\n\n"
        "• <b>Поиск:</b> быстрый без ограничений, до 15 глубоких поисков в день\n"
        "• <b>Отслеживания:</b> до 5 сразу, закрепление одного рейса, проверки каждые 30–60 мин\n"
        "• <b>Аналитика:</b> история за 30 дней, лучший сайт и прогноз «брать или ждать»\n"
        "• <b>В беседе:</b> до 3 общих отслеживаний и выбор порога 3 / 5 / 10%"
    )
    if charge_id:
        body += f"\n\nID оплаты (для /paysupport): <code>{escape(_short_charge(charge_id))}</code>"
    return body


def tier_for_admin(*, settings: Any = None, payer_id: int | None = None) -> EffectiveTier:
    """Полный безлимитный уровень для администраторов из TG_ALLOWED_IDS."""
    return EffectiveTier(
        name="b2b_pro",
        rank=0,
        allow_flight_filter=True,
        allow_full_history=True,
        allow_price_changes_mode=True,
        allow_buyer_reminders=True,
        allow_anomaly_alerts=True,
        daily_search_limit=0,
        daily_deep_limit=ADMIN_UNLIMITED,
        poll_intervals=PRO_POLL_INTERVALS,
        branding_text=None,
        payer_id=payer_id,
        valid_until=FOREVER_VALID_UNTIL,
        trip_cap=ADMIN_UNLIMITED,
        unique_route_cap=ADMIN_UNLIMITED,
        chat_cap=ADMIN_UNLIMITED,
    )


def _short_charge(charge_id: str | None) -> str:
    if not charge_id:
        return "—"
    return charge_id if len(charge_id) <= 18 else f"{charge_id[:8]}…{charge_id[-6:]}"


def _progress_bar(pct: float, width: int = 10) -> str:
    filled = max(0, min(width, int(round(pct / 100.0 * width))))
    return "█" * filled + "░" * (width - filled)


def poll_interval_for_tier(depart: date, today: date, intervals: tuple[int, int, int]) -> int:
    days = (depart - today).days
    if days > 30:
        return intervals[0]
    if days >= 8:
        return intervals[1]
    return intervals[2]


def tier_for_plan(plan: str, *, settings: Any = None, branding_text: str | None = None,
                  payer_id: int | None = None, valid_until: float | None = None,
                  trip_cap: int | None = None, unique_route_cap: int | None = None,
                  chat_cap: int | None = None) -> EffectiveTier:
    free_subs = max(1, int(getattr(settings, "billing_free_subs", 1) or 1))
    free_daily = max(0, int(getattr(settings, "billing_free_daily_searches", 5)))
    free_deep = max(0, int(getattr(settings, "billing_free_daily_deep", 0)))
    free_group = max(1, int(getattr(settings, "billing_free_group_trips", 1) or 1))
    if plan == "b2b_pro":
        return EffectiveTier(
            name="b2b_pro",
            rank=0,
            allow_flight_filter=True,
            allow_full_history=True,
            allow_price_changes_mode=True,
            allow_buyer_reminders=True,
            allow_anomaly_alerts=True,
            daily_search_limit=80,
            daily_deep_limit=25,
            poll_intervals=PRO_POLL_INTERVALS,
            branding_text=branding_text,
            payer_id=payer_id,
            valid_until=valid_until,
            trip_cap=25 if trip_cap is None else trip_cap,
            unique_route_cap=20 if unique_route_cap is None else unique_route_cap,
            chat_cap=3 if chat_cap is None else chat_cap,
        )
    if plan == "b2b_start":
        return EffectiveTier(
            name="b2b_start",
            rank=0,
            allow_flight_filter=True,
            allow_full_history=True,
            allow_price_changes_mode=True,
            allow_buyer_reminders=True,
            allow_anomaly_alerts=True,
            daily_search_limit=40,
            daily_deep_limit=10,
            poll_intervals=STANDARD_POLL_INTERVALS,
            branding_text=branding_text,
            payer_id=payer_id,
            valid_until=valid_until,
            trip_cap=10 if trip_cap is None else trip_cap,
            unique_route_cap=10 if unique_route_cap is None else unique_route_cap,
            chat_cap=1 if chat_cap is None else chat_cap,
        )
    if plan == "plus":
        return EffectiveTier(
            name="plus",
            rank=1,
            allow_flight_filter=True,
            allow_full_history=True,
            allow_price_changes_mode=True,
            allow_buyer_reminders=False,
            allow_anomaly_alerts=False,
            daily_search_limit=0,  # Быстрый поиск без лимита, глубокий учитывается отдельно.
            daily_deep_limit=15,
            poll_intervals=STANDARD_POLL_INTERVALS,
            branding_text=branding_text,
            payer_id=payer_id,
            valid_until=valid_until,
            trip_cap=5 if trip_cap is None else trip_cap,
            unique_route_cap=5 if unique_route_cap is None else unique_route_cap,
            chat_cap=3 if chat_cap is None else chat_cap,
        )
    if plan == "trip_group":
        return EffectiveTier(
            name="trip_group",
            rank=1,
            allow_flight_filter=True,
            allow_full_history=True,
            allow_price_changes_mode=True,
            allow_buyer_reminders=True,
            allow_anomaly_alerts=False,
            daily_search_limit=30,
            daily_deep_limit=free_deep,
            poll_intervals=STANDARD_POLL_INTERVALS,
            branding_text=branding_text,
            payer_id=payer_id,
            valid_until=valid_until,
            trip_cap=1,
            unique_route_cap=1,
            chat_cap=1,
        )
    if plan == "trip_solo":
        return EffectiveTier(
            name="trip_solo",
            rank=1,
            allow_flight_filter=True,
            allow_full_history=True,
            allow_price_changes_mode=True,
            allow_buyer_reminders=False,
            allow_anomaly_alerts=False,
            daily_search_limit=30,
            daily_deep_limit=free_deep,
            poll_intervals=STANDARD_POLL_INTERVALS,
            branding_text=branding_text,
            payer_id=payer_id,
            valid_until=valid_until,
            trip_cap=1,
            unique_route_cap=1,
            chat_cap=0,
        )
    return EffectiveTier(
        name="free",
        rank=2,
        allow_flight_filter=False,
        allow_full_history=False,
        allow_price_changes_mode=False,
        allow_buyer_reminders=False,
        allow_anomaly_alerts=False,
        daily_search_limit=free_daily,
        daily_deep_limit=free_deep,
        poll_intervals=FREE_POLL_INTERVALS,
        trip_cap=free_subs,
        unique_route_cap=free_subs,
        chat_cap=free_group,
    )


class BillingStore:
    def __init__(self, path: Path | str, settings: Any = None) -> None:
        self.path = Path(path)
        self.s = settings
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            cols = {r[1] for r in db.execute("PRAGMA table_info(entitlements)")}
            if "alert_min_pct" not in cols:
                db.execute("ALTER TABLE entitlements ADD COLUMN alert_min_pct INTEGER NOT NULL DEFAULT 3")
            if "last_buyer_reminder_at" not in cols:
                db.execute("ALTER TABLE entitlements ADD COLUMN last_buyer_reminder_at REAL")
            self._ensure_plus_plan_constraint(db)

    @staticmethod
    def _ensure_plus_plan_constraint(db: sqlite3.Connection) -> None:
        """Безопасная миграция CHECK-ограничения entitlements на добавление тарифа 'plus'."""
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'entitlements'"
        ).fetchone()
        if row is None or "'plus'" in (row[0] or ""):
            return
        db.execute("ALTER TABLE entitlements RENAME TO _entitlements_old")
        db.execute(
            """CREATE TABLE entitlements (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                scope                TEXT NOT NULL CHECK (scope IN ('user', 'sub', 'chat')),
                scope_id             INTEGER NOT NULL,
                plan                 TEXT NOT NULL CHECK (plan IN ('plus', 'trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')),
                payer_id             INTEGER NOT NULL,
                order_id             INTEGER REFERENCES payment_orders(id),
                locked_route_key     TEXT,
                valid_from           REAL NOT NULL,
                valid_until          REAL NOT NULL,
                active               INTEGER NOT NULL DEFAULT 1,
                trip_cap             INTEGER NOT NULL DEFAULT 1,
                unique_route_cap     INTEGER NOT NULL DEFAULT 1,
                chat_cap             INTEGER NOT NULL DEFAULT 0,
                deep_credits         INTEGER NOT NULL DEFAULT 0,
                branding_text        TEXT,
                branding_logo_path   TEXT,
                auto_renew_charge_id TEXT,
                canceled_at          REAL,
                first_ok_check_at    REAL,
                refund_offered_at    REAL,
                expiry_warned_at     REAL,
                alert_min_pct        INTEGER NOT NULL DEFAULT 3,
                last_buyer_reminder_at REAL,
                created_at           REAL NOT NULL,
                updated_at           REAL NOT NULL
            )"""
        )
        db.execute(
            """INSERT INTO entitlements (
                   id, scope, scope_id, plan, payer_id, order_id, locked_route_key,
                   valid_from, valid_until, active, trip_cap, unique_route_cap,
                   chat_cap, deep_credits, branding_text, branding_logo_path,
                   auto_renew_charge_id, canceled_at, first_ok_check_at,
                   refund_offered_at, expiry_warned_at, alert_min_pct,
                   last_buyer_reminder_at, created_at, updated_at
               )
               SELECT id, scope, scope_id, plan, payer_id, order_id, locked_route_key,
                      valid_from, valid_until, active, trip_cap, unique_route_cap,
                      chat_cap, deep_credits, branding_text, branding_logo_path,
                      auto_renew_charge_id, canceled_at, first_ok_check_at,
                      refund_offered_at, expiry_warned_at, alert_min_pct,
                      last_buyer_reminder_at, created_at, updated_at
               FROM _entitlements_old"""
        )
        db.execute("DROP TABLE _entitlements_old")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_entitlements_active_scope "
            "ON entitlements (scope, scope_id) "
            "WHERE active = 1 AND plan IN ('plus', 'trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')"
        )
        db.execute("CREATE INDEX IF NOT EXISTS ix_entitlements_payer ON entitlements (payer_id, active)")
        db.execute("CREATE INDEX IF NOT EXISTS ix_entitlements_valid ON entitlements (active, valid_until)")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _tx(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _row_order(row: sqlite3.Row) -> Order:
        return Order(
            id=int(row["id"]),
            tg_id=int(row["tg_id"]),
            sku=row["sku"],
            target_sub_id=row["target_sub_id"],
            target_chat_id=row["target_chat_id"],
            draft_json=row["draft_json"],
            stars_amount=int(row["stars_amount"]),
            currency=row["currency"],
            subscription_period=row["subscription_period"],
            status=row["status"],
            telegram_payment_charge_id=row["telegram_payment_charge_id"],
            provider_payment_charge_id=row["provider_payment_charge_id"],
            invoice_link=row["invoice_link"],
            failure_reason=row["failure_reason"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            paid_at=float(row["paid_at"]) if row["paid_at"] is not None else None,
            refunded_at=float(row["refunded_at"]) if row["refunded_at"] is not None else None,
        )

    @staticmethod
    def _row_ent(row: sqlite3.Row) -> Entitlement:
        return Entitlement(
            id=int(row["id"]),
            scope=row["scope"],
            scope_id=int(row["scope_id"]),
            plan=row["plan"],
            payer_id=int(row["payer_id"]),
            order_id=row["order_id"],
            locked_route_key=row["locked_route_key"],
            valid_from=float(row["valid_from"]),
            valid_until=float(row["valid_until"]),
            active=bool(row["active"]),
            trip_cap=int(row["trip_cap"]),
            unique_route_cap=int(row["unique_route_cap"]),
            chat_cap=int(row["chat_cap"]),
            deep_credits=int(row["deep_credits"]),
            branding_text=row["branding_text"],
            branding_logo_path=row["branding_logo_path"],
            auto_renew_charge_id=row["auto_renew_charge_id"],
            canceled_at=float(row["canceled_at"]) if row["canceled_at"] is not None else None,
            first_ok_check_at=float(row["first_ok_check_at"]) if row["first_ok_check_at"] is not None else None,
            refund_offered_at=float(row["refund_offered_at"]) if row["refund_offered_at"] is not None else None,
            expiry_warned_at=float(row["expiry_warned_at"]) if row["expiry_warned_at"] is not None else None,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            alert_min_pct=int(row["alert_min_pct"]) if "alert_min_pct" in row.keys() and row["alert_min_pct"] else 3,
            last_buyer_reminder_at=(
                float(row["last_buyer_reminder_at"])
                if "last_buyer_reminder_at" in row.keys() and row["last_buyer_reminder_at"] is not None
                else None
            ),
        )

    @staticmethod
    def _audit(db: sqlite3.Connection, actor_id: int, event: str, now: float, *,
               order_id: int | None = None, ent_id: int | None = None, detail: dict | None = None) -> None:
        db.execute(
            "INSERT INTO billing_audit (order_id, ent_id, actor_id, event, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, ent_id, int(actor_id), event,
             json.dumps(detail, ensure_ascii=False) if detail else None, float(now)),
        )

    def _cap_for(self, plan: str) -> int:
        if plan == "b2b_pro":
            return int(getattr(self.s, "billing_b2b_pro_cap", 4) or 0)
        if plan == "b2b_start":
            return int(getattr(self.s, "billing_b2b_start_cap", 10) or 0)
        return 0

    def _count_active_b2b_in(self, db: sqlite3.Connection, plan: str, now: float) -> int:
        row = db.execute(
            "SELECT COUNT(*) FROM entitlements "
            "WHERE scope = 'user' AND plan = ? AND active = 1 AND valid_until > ?",
            (plan, float(now)),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_active_b2b(self, plan: str, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            return self._count_active_b2b_in(db, plan, ts)

    def _active_ent_in(self, db: sqlite3.Connection, scope: str, scope_id: int, now: float) -> Entitlement | None:
        row = db.execute(
            "SELECT * FROM entitlements WHERE scope = ? AND scope_id = ? AND active = 1 AND valid_until > ?",
            (scope, int(scope_id), float(now)),
        ).fetchone()
        return self._row_ent(row) if row else None

    def active_entitlement_for_sub(self, sub_id: int, now: float | None = None) -> Entitlement | None:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            return self._active_ent_in(db, "sub", sub_id, ts)

    def active_plus_for_user(self, tg_id: int, now: float | None = None) -> Entitlement | None:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            ent = self._active_ent_in(db, "user", tg_id, ts)
            return ent if (ent is not None and ent.plan == "plus") else None

    def active_b2b_for_user(self, tg_id: int, now: float | None = None) -> Entitlement | None:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            ent = self._active_ent_in(db, "user", tg_id, ts)
            return ent if (ent is not None and ent.plan in ("b2b_start", "b2b_pro")) else None

    def active_b2b_for_chat(self, chat_id: int, now: float | None = None) -> Entitlement | None:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            return self._active_ent_in(db, "chat", chat_id, ts)

    def active_sub_entitlements_for_payer(self, payer_id: int, now: float | None = None) -> list[Entitlement]:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND payer_id = ? "
                "AND active = 1 AND valid_until > ? ORDER BY valid_until ASC, id ASC",
                (int(payer_id), ts),
            ).fetchall()
            return [self._row_ent(r) for r in rows]

    def expire_entitlements(self, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? "
                "WHERE active = 1 AND valid_until <= ?",
                (ts, ts),
            )
            return int(cur.rowcount)

    def expire_pending(self, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE payment_orders SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at <= ?",
                (ts,),
            )
            return int(cur.rowcount)

    def create_order(
        self,
        tg_id: int,
        sku: str,
        *,
        target_sub_id: int | None = None,
        target_chat_id: int | None = None,
        draft_json: str | None = None,
        now: float | None = None,
        capacity_full: bool = False,
    ) -> Order:
        spec = SKU_CATALOG.get(sku)
        if spec is None:
            raise ValueError("Неизвестный тариф.")
        if draft_json is not None and len(draft_json.encode("utf-8")) > 4096:
            raise ValueError("Слишком большой черновик заказа.")
        ts = time.time() if now is None else float(now)
        ttl = int(getattr(self.s, "billing_order_ttl_seconds", 1800) or 1800)

        with self._tx() as db:
            if sku in ("trip_solo", "trip_group") and target_sub_id is None and not draft_json:
                raise ValueError("Выберите поездку для подключения Trip Pass.")
            if sku in ("trip_solo", "trip_group") and target_sub_id is not None:
                ent = self._active_ent_in(db, "sub", target_sub_id, ts)
                if ent is not None and ent.plan == spec.plan:
                    raise ValueError("Про-режим для этой поездки уже активен.")
                if sku == "trip_group" and ent is not None and ent.plan == "trip_solo":
                    raise ValueError("На этой поездке уже есть личный Trip Pass — используйте апгрейд за 150 ⭐.")
            if sku == "trip_upgrade":
                if target_sub_id is None:
                    raise ValueError("Не указана поездка для апгрейда.")
                ent = self._active_ent_in(db, "sub", target_sub_id, ts)
                if ent is None or ent.plan != "trip_solo":
                    raise ValueError("Для апгрейда нужен активный личный Trip Pass.")
            if sku in ("trip_solo_ext30", "trip_group_ext30"):
                if target_sub_id is None:
                    raise ValueError("Не указана поездка для продления.")
                ent = self._active_ent_in(db, "sub", target_sub_id, ts)
                expected = "trip_solo" if sku == "trip_solo_ext30" else "trip_group"
                if ent is None or ent.plan != expected:
                    raise ValueError("Нет активного Trip Pass для продления.")
            if sku in ("plus_7d", "plus_30d", "plus_90d"):
                existing = self._active_ent_in(db, "user", tg_id, ts)
                if existing is not None and existing.plan in ("b2b_start", "b2b_pro"):
                    raise ValueError("У вас уже активен тариф B2B — все возможности Plus уже включены.")
            if sku in ("b2b_start", "b2b_pro"):
                existing = self._active_ent_in(db, "user", tg_id, ts)
                is_same_renewal = existing is not None and existing.plan == spec.plan
                if not is_same_renewal:
                    cap = self._cap_for(spec.plan)
                    if capacity_full and spec.plan == "b2b_pro":
                        raise ValueError("Свободные слоты на «B2B Про» временно заняты.")
                    if cap > 0 and self._count_active_b2b_in(db, spec.plan, ts) >= cap:
                        raise ValueError(f"Свободные слоты на «{PLAN_TITLES[spec.plan]}» сейчас заняты.")

            cur = db.execute(
                """INSERT INTO payment_orders (
                       tg_id, sku, target_sub_id, target_chat_id, draft_json,
                       stars_amount, currency, subscription_period, status,
                       created_at, expires_at
                   ) VALUES (?, ?, ?, ?, ?, ?, 'XTR', ?, 'pending', ?, ?)""",
                (int(tg_id), sku, target_sub_id, target_chat_id, draft_json,
                 spec.stars, spec.subscription_period, ts, ts + ttl),
            )
            oid = int(cur.lastrowid)
            self._audit(db, tg_id, "order_created", ts, order_id=oid, detail={"sku": sku, "stars": spec.stars})
            row = db.execute("SELECT * FROM payment_orders WHERE id = ?", (oid,)).fetchone()
            return self._row_order(row)

    def get_order(self, order_id: int) -> Order | None:
        with self._tx(write=False) as db:
            row = db.execute("SELECT * FROM payment_orders WHERE id = ?", (int(order_id),)).fetchone()
            return self._row_order(row) if row else None

    def latest_paid_order_for_sub(self, sub_id: int) -> Order | None:
        with self._tx(write=False) as db:
            row = db.execute(
                "SELECT * FROM payment_orders WHERE target_sub_id = ? AND status = 'paid' "
                "ORDER BY paid_at DESC, id DESC LIMIT 1",
                (int(sub_id),),
            ).fetchone()
            return self._row_order(row) if row else None

    def set_invoice_link(self, order_id: int, link: str) -> None:
        with self._tx() as db:
            db.execute("UPDATE payment_orders SET invoice_link = ? WHERE id = ?", (link, int(order_id)))

    def validate_pre_checkout(
        self,
        payload: str | None,
        tg_id: int,
        currency: str,
        total_amount: int,
        now: float | None = None,
        *,
        sub_active_fn: Callable[[int], bool] | None = None,
        capacity_full: bool = False,
    ) -> tuple[bool, str]:
        """Быстрая проверка заказа в SQLite для answerPreCheckoutQuery (без сети)."""
        oid = parse_order_id(payload)
        if oid is None:
            return False, "Счёт устарел. Закройте окно и откройте оплату заново — звёзды не списаны."
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            row = db.execute("SELECT * FROM payment_orders WHERE id = ?", (oid,)).fetchone()
            if row is None:
                return False, "Счёт устарел. Закройте окно и откройте оплату заново — звёзды не списаны."
            order = self._row_order(row)
            if order.sku.startswith("b2b_"):
                return False, "Тариф больше недоступен. Звёзды не списаны."
            if order.status != "pending" or order.expires_at <= ts:
                if order.status == "paid":
                    return False, "Эту поездку уже оплатил другой участник беседы — звёзды не списаны."
                return False, "Счёт устарел. Закройте окно и откройте оплату заново — звёзды не списаны."
            if currency != "XTR" or int(total_amount) != order.stars_amount:
                return False, "Параметры счёта изменились. Откройте оплату заново — звёзды не списаны."
            if order.target_sub_id is not None and sub_active_fn is not None and not sub_active_fn(order.target_sub_id):
                return False, "Поездка уже завершена или удалена. Звёзды не списаны."

            spec = SKU_CATALOG.get(order.sku)
            if spec is None:
                return False, "Параметры счёта изменились. Откройте оплату заново — звёзды не списаны."

            if order.sku == "trip_group" and order.target_sub_id is not None:
                ent = self._active_ent_in(db, "sub", order.target_sub_id, ts)
                if ent is not None and ent.plan == "trip_group":
                    return False, "Эту поездку уже оплатил другой участник беседы — звёзды не списаны."
            if order.sku == "trip_solo" and order.target_sub_id is not None:
                ent = self._active_ent_in(db, "sub", order.target_sub_id, ts)
                if ent is not None and ent.plan in ("trip_solo", "trip_group"):
                    return False, "Про-режим для этой поездки уже оплачен — звёзды не списаны."
            if order.sku == "trip_upgrade" and order.target_sub_id is not None:
                ent = self._active_ent_in(db, "sub", order.target_sub_id, ts)
                if ent is None or ent.plan != "trip_solo":
                    return False, "Апгрейд уже выполнен или личный Trip Pass истёк — звёзды не списаны."
            if order.sku in ("plus_7d", "plus_30d", "plus_90d"):
                existing = self._active_ent_in(db, "user", tg_id, ts)
                if existing is not None and existing.plan in ("b2b_start", "b2b_pro"):
                    return False, "У вас уже активен тариф B2B — все возможности Plus уже включены."
            if order.sku in ("b2b_start", "b2b_pro"):
                existing = self._active_ent_in(db, "user", tg_id, ts)
                is_same = existing is not None and existing.plan == spec.plan
                if not is_same:
                    cap = self._cap_for(spec.plan)
                    if (capacity_full and spec.plan == "b2b_pro") or (
                        cap > 0 and self._count_active_b2b_in(db, spec.plan, ts) >= cap
                    ):
                        return False, "Свободные слоты на этом тарифе только что закончились. Звёзды не списаны."
        return True, ""

    def _apply_entitlement(
        self,
        db: sqlite3.Connection,
        order: Order,
        spec: SkuSpec,
        charge_id: str,
        now: float,
        *,
        depart_ts: float | None = None,
        locked_route_key: str | None = None,
        is_recurring: bool = False,
        target_sub_id: int | None = None,
    ) -> Entitlement:
        sub_id = target_sub_id if target_sub_id is not None else order.target_sub_id
        if order.sku in ("trip_solo", "trip_group"):
            if sub_id is None:
                raise ValueError("Отсутствует target_sub_id для Trip Pass.")
            max_days = int(getattr(self.s, "billing_trip_max_days", spec.max_days) or spec.max_days)
            valid_until = now + max_days * DAY_SECONDS
            if depart_ts is not None:
                valid_until = min(valid_until, depart_ts)
            valid_until = max(valid_until, now + 60.0)
            existing = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND scope_id = ? AND active = 1",
                (int(sub_id),),
            ).fetchone()
            if existing is not None:
                db.execute("UPDATE entitlements SET active = 0, updated_at = ? WHERE id = ?", (now, existing["id"]))
            cur = db.execute(
                """INSERT INTO entitlements (
                       scope, scope_id, plan, payer_id, order_id, locked_route_key,
                       valid_from, valid_until, active, trip_cap, unique_route_cap,
                       chat_cap, deep_credits, created_at, updated_at
                   ) VALUES ('sub', ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                (int(sub_id), spec.plan, order.tg_id, order.id, locked_route_key,
                 now, valid_until, spec.trip_cap, spec.unique_route_cap,
                 spec.chat_cap, spec.deep_credits, now, now),
            )
            ent_id = int(cur.lastrowid)
        elif order.sku == "trip_upgrade":
            if sub_id is None:
                raise ValueError("Отсутствует target_sub_id для апгрейда.")
            row = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND scope_id = ? AND active = 1",
                (int(sub_id),),
            ).fetchone()
            if row is None or row["plan"] != "trip_solo":
                raise ValueError("Личный Trip Pass для апгрейда не найден.")
            db.execute(
                """UPDATE entitlements
                   SET plan = 'trip_group', order_id = ?, chat_cap = 1,
                       deep_credits = deep_credits + ?, updated_at = ?
                   WHERE id = ?""",
                (order.id, spec.deep_credits, now, row["id"]),
            )
            ent_id = int(row["id"])
        elif order.sku in ("trip_solo_ext30", "trip_group_ext30"):
            if sub_id is None:
                raise ValueError("Отсутствует target_sub_id для продления.")
            row = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND scope_id = ? AND active = 1",
                (int(sub_id),),
            ).fetchone()
            if row is None:
                raise ValueError("Trip Pass для продления не найден.")
            base = max(float(row["valid_until"]), now)
            new_until = base + spec.max_days * DAY_SECONDS
            if depart_ts is not None:
                new_until = min(new_until, max(base, depart_ts))
            db.execute(
                "UPDATE entitlements SET valid_until = ?, expiry_warned_at = NULL, updated_at = ? WHERE id = ?",
                (new_until, now, row["id"]),
            )
            ent_id = int(row["id"])
        elif order.sku in ("plus_7d", "plus_30d", "plus_90d"):
            existing = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'user' AND scope_id = ? AND active = 1",
                (order.tg_id,),
            ).fetchone()
            if existing is not None and existing["plan"] == "plus":
                base = max(float(existing["valid_until"]), now)
                new_until = base + spec.max_days * DAY_SECONDS
                db.execute(
                    """UPDATE entitlements
                       SET payer_id = ?, order_id = ?, valid_until = ?,
                           trip_cap = ?, unique_route_cap = ?, chat_cap = ?,
                           expiry_warned_at = NULL, updated_at = ?
                       WHERE id = ?""",
                    (order.tg_id, order.id, new_until,
                     spec.trip_cap, spec.unique_route_cap, spec.chat_cap,
                     now, existing["id"]),
                )
                ent_id = int(existing["id"])
            else:
                if existing is not None:
                    db.execute("UPDATE entitlements SET active = 0, updated_at = ? WHERE id = ?", (now, existing["id"]))
                new_until = now + spec.max_days * DAY_SECONDS
                cur = db.execute(
                    """INSERT INTO entitlements (
                           scope, scope_id, plan, payer_id, order_id,
                           valid_from, valid_until, active, trip_cap, unique_route_cap,
                           chat_cap, deep_credits, created_at, updated_at
                       ) VALUES ('user', ?, 'plus', ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?)""",
                    (order.tg_id, order.tg_id, order.id,
                     now, new_until, spec.trip_cap, spec.unique_route_cap,
                     spec.chat_cap, now, now),
                )
                ent_id = int(cur.lastrowid)
        elif order.sku in ("b2b_start", "b2b_pro"):
            existing = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'user' AND scope_id = ? AND active = 1",
                (order.tg_id,),
            ).fetchone()
            if existing is not None:
                base = max(float(existing["valid_until"]), now) if (is_recurring or existing["plan"] == spec.plan) else now
                new_until = base + spec.max_days * DAY_SECONDS
                db.execute(
                    """UPDATE entitlements
                       SET plan = ?, payer_id = ?, order_id = ?, valid_until = ?,
                           trip_cap = ?, unique_route_cap = ?, chat_cap = ?,
                           auto_renew_charge_id = ?, canceled_at = NULL, updated_at = ?
                       WHERE id = ?""",
                    (spec.plan, order.tg_id, order.id, new_until,
                     spec.trip_cap, spec.unique_route_cap, spec.chat_cap,
                     charge_id, now, existing["id"]),
                )
                ent_id = int(existing["id"])
                db.execute(
                    """UPDATE entitlements
                       SET plan = ?, valid_until = ?, trip_cap = ?, unique_route_cap = ?,
                           chat_cap = ?, canceled_at = NULL, updated_at = ?
                       WHERE scope = 'chat' AND payer_id = ? AND active = 1""",
                    (spec.plan, new_until, spec.trip_cap, spec.unique_route_cap,
                     spec.chat_cap, now, order.tg_id),
                )
            else:
                new_until = now + spec.max_days * DAY_SECONDS
                cur = db.execute(
                    """INSERT INTO entitlements (
                           scope, scope_id, plan, payer_id, order_id,
                           valid_from, valid_until, active, trip_cap, unique_route_cap,
                           chat_cap, deep_credits, auto_renew_charge_id, created_at, updated_at
                       ) VALUES ('user', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?, ?)""",
                    (order.tg_id, spec.plan, order.tg_id, order.id,
                     now, new_until, spec.trip_cap, spec.unique_route_cap,
                     spec.chat_cap, charge_id, now, now),
                )
                ent_id = int(cur.lastrowid)
        else:
            raise ValueError(f"Неизвестный SKU: {order.sku}")

        row = db.execute("SELECT * FROM entitlements WHERE id = ?", (ent_id,)).fetchone()
        return self._row_ent(row)

    def apply_successful_payment(
        self,
        payload: str | None,
        tg_id: int,
        currency: str,
        total_amount: int,
        charge_id: str,
        provider_charge_id: str | None = None,
        now: float | None = None,
        *,
        depart_ts: float | None = None,
        locked_route_key: str | None = None,
        is_recurring: bool = False,
        on_paid: Callable[[sqlite3.Connection, Order], int | None] | None = None,
    ) -> PaymentOutcome:
        """Идемпотентная фиксация успешной оплаты Stars и атомарная выдача прав."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            dup = db.execute(
                "SELECT * FROM payment_orders WHERE telegram_payment_charge_id = ?",
                (charge_id,),
            ).fetchone()
            if dup is not None:
                order = self._row_order(dup)
                ent_row = db.execute(
                    "SELECT * FROM entitlements WHERE order_id = ? ORDER BY id DESC LIMIT 1",
                    (order.id,),
                ).fetchone()
                return PaymentOutcome(order, self._row_ent(ent_row) if ent_row else None, already_processed=True)

            oid = parse_order_id(payload)
            if oid is None:
                return PaymentOutcome(None, None, needs_refund=True, reason="invalid_payload")
            row = db.execute("SELECT * FROM payment_orders WHERE id = ?", (oid,)).fetchone()
            if row is None:
                return PaymentOutcome(None, None, needs_refund=True, reason="order_not_found")
            order = self._row_order(row)
            spec = SKU_CATALOG.get(order.sku)
            if spec is None or currency != "XTR" or int(total_amount) != order.stars_amount:
                db.execute(
                    "UPDATE payment_orders SET status = 'failed', failure_reason = 'amount_mismatch', "
                    "telegram_payment_charge_id = ?, provider_payment_charge_id = ?, paid_at = ? WHERE id = ?",
                    (charge_id, provider_charge_id, ts, order.id),
                )
                self._audit(db, tg_id, "payment_mismatch", ts, order_id=order.id,
                            detail={"charge_id": charge_id, "amount": total_amount, "currency": currency})
                return PaymentOutcome(order, None, needs_refund=True, reason="amount_mismatch")

            # Автопродление нативной подписки B2B приходит с тем же payload первого заказа.
            if order.status == "paid" and is_recurring and spec.subscription_period:
                cur = db.execute(
                    """INSERT INTO payment_orders (
                           tg_id, sku, target_sub_id, target_chat_id, stars_amount, currency,
                           subscription_period, status, telegram_payment_charge_id,
                           provider_payment_charge_id, created_at, expires_at, paid_at
                       ) VALUES (?, ?, ?, ?, ?, 'XTR', ?, 'paid', ?, ?, ?, ?, ?)""",
                    (order.tg_id, order.sku, order.target_sub_id, order.target_chat_id,
                     order.stars_amount, order.subscription_period, charge_id,
                     provider_charge_id, ts, ts, ts),
                )
                new_order = self._row_order(
                    db.execute("SELECT * FROM payment_orders WHERE id = ?", (cur.lastrowid,)).fetchone()
                )
                ent = self._apply_entitlement(db, new_order, spec, charge_id, ts, is_recurring=True)
                self._audit(db, tg_id, "recurring_paid", ts, order_id=new_order.id, ent_id=ent.id,
                            detail={"sku": new_order.sku, "charge_id": charge_id})
                return PaymentOutcome(new_order, ent)

            if order.status != "pending":
                self._audit(db, tg_id, "payment_conflict", ts, order_id=order.id,
                            detail={"status": order.status, "charge_id": charge_id})
                return PaymentOutcome(order, None, needs_refund=True, reason="duplicate_order")

            created_sub_id = None
            if on_paid is not None:
                created_sub_id = on_paid(db, order)
            target_sub_id = created_sub_id if created_sub_id is not None else order.target_sub_id

            # Защита от гонки: двое оплатили одну и ту же беседу разными заказами.
            if order.sku == "trip_group" and target_sub_id is not None:
                existing_grp = self._active_ent_in(db, "sub", target_sub_id, ts)
                if existing_grp is not None and existing_grp.plan == "trip_group":
                    db.execute(
                        "UPDATE payment_orders SET status = 'failed', failure_reason = 'already_paid_by_other', "
                        "telegram_payment_charge_id = ?, provider_payment_charge_id = ?, paid_at = ? WHERE id = ?",
                        (charge_id, provider_charge_id, ts, order.id),
                    )
                    self._audit(db, tg_id, "payment_duplicate_trip", ts, order_id=order.id,
                                detail={"sub_id": target_sub_id, "charge_id": charge_id})
                    return PaymentOutcome(order, None, needs_refund=True, reason="already_paid_by_other")

            db.execute(
                """UPDATE payment_orders
                   SET status = 'paid', target_sub_id = ?, telegram_payment_charge_id = ?,
                       provider_payment_charge_id = ?, paid_at = ?
                   WHERE id = ?""",
                (target_sub_id, charge_id, provider_charge_id, ts, order.id),
            )
            paid_order = self._row_order(
                db.execute("SELECT * FROM payment_orders WHERE id = ?", (order.id,)).fetchone()
            )
            try:
                ent = self._apply_entitlement(
                    db, paid_order, spec, charge_id, ts,
                    depart_ts=depart_ts, locked_route_key=locked_route_key, is_recurring=is_recurring,
                    target_sub_id=target_sub_id,
                )
            except ValueError as exc:
                db.execute(
                    "UPDATE payment_orders SET status = 'failed', failure_reason = ? WHERE id = ?",
                    (str(exc)[:180], order.id),
                )
                self._audit(db, tg_id, "payment_apply_failed", ts, order_id=order.id,
                            detail={"error": str(exc), "charge_id": charge_id})
                return PaymentOutcome(paid_order, None, needs_refund=True, reason=str(exc))

            self._audit(db, tg_id, "payment_applied", ts, order_id=paid_order.id, ent_id=ent.id,
                        detail={"sku": paid_order.sku, "stars": paid_order.stars_amount, "charge_id": charge_id})
            return PaymentOutcome(paid_order, ent)

    def mark_refunded(self, order_id: int, actor_id: int, reason: str, now: float | None = None) -> Order:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            row = db.execute("SELECT * FROM payment_orders WHERE id = ?", (int(order_id),)).fetchone()
            if row is None:
                raise ValueError("Заказ не найден.")
            order = self._row_order(row)
            if order.status == "refunded":
                return order
            db.execute(
                "UPDATE payment_orders SET status = 'refunded', refunded_at = ?, failure_reason = ? WHERE id = ?",
                (ts, reason[:180], order.id),
            )
            if order.sku == "trip_upgrade" and order.target_sub_id is not None:
                prev = db.execute(
                    "SELECT id FROM payment_orders WHERE target_sub_id = ? AND sku = 'trip_solo' "
                    "AND status = 'paid' ORDER BY id DESC LIMIT 1",
                    (order.target_sub_id,),
                ).fetchone()
                db.execute(
                    """UPDATE entitlements
                       SET plan = 'trip_solo', chat_cap = 0, order_id = ?,
                           deep_credits = MAX(deep_credits - 5, 0), updated_at = ?
                       WHERE scope = 'sub' AND scope_id = ? AND active = 1 AND plan = 'trip_group'""",
                    (prev["id"] if prev else None, ts, order.target_sub_id),
                )
            elif order.sku in ("trip_solo_ext30", "trip_group_ext30") and order.target_sub_id is not None:
                db.execute(
                    """UPDATE entitlements
                       SET valid_until = MAX(valid_from, valid_until - ?), updated_at = ?
                       WHERE scope = 'sub' AND scope_id = ? AND active = 1""",
                    (30 * DAY_SECONDS, ts, order.target_sub_id),
                )
            elif order.sku in ("plus_7d", "plus_30d", "plus_90d"):
                spec = SKU_CATALOG.get(order.sku)
                ent_row = db.execute(
                    "SELECT * FROM entitlements WHERE scope = 'user' AND scope_id = ? AND plan = 'plus' AND active = 1",
                    (order.tg_id,),
                ).fetchone()
                if ent_row is not None:
                    cut = (spec.max_days if spec else 30) * DAY_SECONDS
                    new_until = float(ent_row["valid_until"]) - cut
                    if ent_row["order_id"] == order.id and new_until <= ts:
                        db.execute("UPDATE entitlements SET active = 0, updated_at = ? WHERE id = ?", (ts, ent_row["id"]))
                    elif new_until <= ts:
                        db.execute("UPDATE entitlements SET active = 0, valid_until = ?, updated_at = ? WHERE id = ?",
                                   (ts, ts, ent_row["id"]))
                    else:
                        db.execute("UPDATE entitlements SET valid_until = ?, updated_at = ? WHERE id = ?",
                                   (new_until, ts, ent_row["id"]))
            elif order.sku in ("b2b_start", "b2b_pro"):
                db.execute(
                    "UPDATE entitlements SET active = 0, updated_at = ? WHERE scope = 'user' AND scope_id = ? AND order_id = ?",
                    (ts, order.tg_id, order.id),
                )
                db.execute(
                    "UPDATE entitlements SET active = 0, updated_at = ? WHERE scope = 'chat' AND payer_id = ? AND active = 1",
                    (ts, order.tg_id),
                )
            else:
                db.execute(
                    "UPDATE entitlements SET active = 0, updated_at = ? WHERE order_id = ?",
                    (ts, order.id),
                )
            self._audit(db, actor_id, "refunded", ts, order_id=order.id, detail={"reason": reason})
            return self._row_order(db.execute("SELECT * FROM payment_orders WHERE id = ?", (order.id,)).fetchone())

    def grant_manual(
        self,
        actor_id: int,
        target_tg_id: int,
        sku: str,
        *,
        target_sub_id: int | None = None,
        target_chat_id: int | None = None,
        extend_plus: bool = False,
        days: int | None = None,
        now: float | None = None,
    ) -> Entitlement:
        if sku == "plus":
            sku = "plus_30d"
        spec = SKU_CATALOG.get(sku)
        if spec is None or sku in ("trip_upgrade", "trip_solo_ext30", "trip_group_ext30"):
            raise ValueError("Для ручной выдачи доступны: plus (plus_7d/plus_30d/plus_90d), b2b_start, b2b_pro.")
        ts = time.time() if now is None else float(now)
        is_forever = days in (FOREVER_DAYS, INFINITE_PLUS_DAYS)
        dur_days = FOREVER_DAYS if is_forever else (days if (days is not None and days > 0) else spec.max_days)
        with self._tx() as db:
            if sku in ("trip_solo", "trip_group"):
                if target_sub_id is None:
                    raise ValueError("Для Trip Pass укажите sub_id.")
                scope, scope_id = "sub", int(target_sub_id)
            else:
                scope, scope_id = "user", int(target_tg_id)
            existing = db.execute(
                "SELECT * FROM entitlements WHERE scope = ? AND scope_id = ? AND active = 1",
                (scope, scope_id),
            ).fetchone()
            if extend_plus and existing and existing["plan"] != "plus" and existing["valid_until"] > ts:
                raise ValueError("Нельзя заменить действующий тариф бонусом Plus.")
            if scope == "user" and spec.plan == "plus" and existing is not None and existing["plan"] == "plus":
                if is_forever or is_forever_ts(float(existing["valid_until"])):
                    valid_until = FOREVER_VALID_UNTIL
                else:
                    base = max(float(existing["valid_until"]), ts)
                    valid_until = base + dur_days * DAY_SECONDS
                db.execute(
                    "UPDATE entitlements SET valid_until = ?, expiry_warned_at = NULL, updated_at = ? WHERE id = ?",
                    (valid_until, ts, existing["id"]),
                )
                ent_id = int(existing["id"])
            else:
                valid_until = FOREVER_VALID_UNTIL if is_forever else (ts + dur_days * DAY_SECONDS)
                db.execute(
                    "UPDATE entitlements SET active = 0, updated_at = ? WHERE scope = ? AND scope_id = ? AND active = 1",
                    (ts, scope, scope_id),
                )
                cur = db.execute(
                    """INSERT INTO entitlements (
                           scope, scope_id, plan, payer_id, valid_from, valid_until, active,
                           trip_cap, unique_route_cap, chat_cap, deep_credits, created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                    (scope, scope_id, spec.plan, int(target_tg_id), ts, valid_until,
                     spec.trip_cap, spec.unique_route_cap, spec.chat_cap, spec.deep_credits, ts, ts),
                )
                ent_id = int(cur.lastrowid)
            if scope == "user" and target_chat_id is not None and target_chat_id < 0:
                db.execute(
                    "UPDATE entitlements SET active = 0, updated_at = ? WHERE scope = 'chat' AND scope_id = ? AND active = 1",
                    (ts, int(target_chat_id)),
                )
                db.execute(
                    """INSERT INTO entitlements (
                           scope, scope_id, plan, payer_id, valid_from, valid_until, active,
                           trip_cap, unique_route_cap, chat_cap, deep_credits, created_at, updated_at
                       ) VALUES ('chat', ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?)""",
                    (int(target_chat_id), spec.plan, int(target_tg_id), ts, valid_until,
                     spec.trip_cap, spec.unique_route_cap, spec.chat_cap, ts, ts),
                )
            self._audit(db, actor_id, "manual_grant", ts, ent_id=ent_id,
                        detail={"target_tg_id": target_tg_id, "sku": sku, "days": dur_days})
            return self._row_ent(db.execute("SELECT * FROM entitlements WHERE id = ?", (ent_id,)).fetchone())

    def revoke_plus(self, actor_id: int, target_tg_id: int, now: float | None = None) -> bool:
        """Снимает активную подписку Plus у пользователя."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? "
                "WHERE scope = 'user' AND scope_id = ? AND plan = 'plus' AND active = 1",
                (ts, int(target_tg_id)),
            )
            if cur.rowcount > 0:
                self._audit(db, actor_id, "manual_revoke_plus", ts, detail={"target_tg_id": int(target_tg_id)})
                return True
            return False

    def active_plus_user_ids(self, now: float | None = None) -> set[int]:
        """Множество tg_id пользователей с активным Plus."""
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT DISTINCT scope_id FROM entitlements "
                "WHERE scope = 'user' AND plan = 'plus' AND active = 1 AND valid_until > ?",
                (ts,),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def list_active_plus(
        self,
        now: float | None = None,
        offset: int = 0,
        limit: int = 10,
    ) -> tuple[list[Entitlement], int]:
        """Страница активных подписок Plus и общее их количество."""
        ts = time.time() if now is None else float(now)
        off = max(0, int(offset))
        lim = max(1, int(limit))
        with self._tx(write=False) as db:
            total = int(
                db.execute(
                    "SELECT COUNT(*) FROM entitlements "
                    "WHERE scope = 'user' AND plan = 'plus' AND active = 1 AND valid_until > ?",
                    (ts,),
                ).fetchone()[0]
            )
            rows = db.execute(
                "SELECT * FROM entitlements "
                "WHERE scope = 'user' AND plan = 'plus' AND active = 1 AND valid_until > ? "
                "ORDER BY valid_until DESC, id DESC LIMIT ? OFFSET ?",
                (ts, lim, off),
            ).fetchall()
        return [self._row_ent(r) for r in rows], total

    def revoke_manual(self, actor_id: int, target_tg_id: int, now: float | None = None) -> bool:
        """Снимает активный пользовательский тариф (Plus / B2B) у target_tg_id."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? "
                "WHERE scope = 'user' AND scope_id = ? AND active = 1",
                (ts, int(target_tg_id)),
            )
            db.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? "
                "WHERE scope = 'chat' AND payer_id = ? AND active = 1",
                (ts, int(target_tg_id)),
            )
            if cur.rowcount > 0:
                self._audit(db, actor_id, "manual_revoke", ts, detail={"target_tg_id": int(target_tg_id)})
                return True
            return False

    def save_pending_grant(
        self,
        actor_id: int,
        username: str,
        sku: str = "plus_30d",
        days: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Сохраняет отложенную выдачу по @username для человека, который ещё не запускал бота."""
        clean = normalize_username(username)
        if not clean:
            raise ValueError("Некорректный @username.")
        if sku == "plus":
            sku = "plus_30d"
        spec = SKU_CATALOG.get(sku)
        if spec is None or sku in ("trip_solo", "trip_group", "trip_upgrade", "trip_solo_ext30", "trip_group_ext30"):
            raise ValueError("Для отложенной выдачи доступны: plus (plus_7d/plus_30d/plus_90d), b2b_start, b2b_pro.")
        dur_days = FOREVER_DAYS if days == FOREVER_DAYS else (days if (days is not None and days > 0) else spec.max_days)
        ts = time.time() if now is None else float(now)
        key = clean.lower()
        with self._tx() as db:
            db.execute(
                "INSERT INTO pending_grants (username_lower, sku, days, actor_id, created_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(username_lower) DO UPDATE SET sku = excluded.sku, days = excluded.days, "
                "actor_id = excluded.actor_id, created_at = excluded.created_at",
                (key, sku, int(dur_days), int(actor_id), ts),
            )
            self._audit(db, actor_id, "pending_grant_created", ts,
                        detail={"username": key, "sku": sku, "days": int(dur_days)})
        return {"username": key, "sku": sku, "days": int(dur_days), "actor_id": int(actor_id), "created_at": ts}

    def get_pending_grant(self, username: str) -> dict[str, Any] | None:
        clean = normalize_username(username)
        if not clean:
            return None
        with self._tx(write=False) as db:
            row = db.execute(
                "SELECT username_lower, sku, days, actor_id, created_at FROM pending_grants WHERE username_lower = ?",
                (clean.lower(),),
            ).fetchone()
            return dict(row) if row else None

    def list_pending_grants(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT username_lower, sku, days, actor_id, created_at FROM pending_grants "
                "ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_pending_grant(self, username: str, actor_id: int, now: float | None = None) -> bool:
        clean = normalize_username(username)
        if not clean:
            return False
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute("DELETE FROM pending_grants WHERE username_lower = ?", (clean.lower(),))
            if cur.rowcount > 0:
                self._audit(db, actor_id, "pending_grant_deleted", ts, detail={"username": clean.lower()})
                return True
            return False

    def claim_pending_grant(self, tg_id: int, username: str | None, now: float | None = None) -> Entitlement | None:
        """Активирует отложенную выдачу по @username, как только человек написал боту."""
        clean = normalize_username(username)
        if not clean:
            return None
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            row = db.execute(
                "SELECT username_lower, sku, days, actor_id FROM pending_grants WHERE username_lower = ?",
                (clean.lower(),),
            ).fetchone()
            if row is None:
                return None
            sku = row["sku"]
            days = int(row["days"])
            actor_id = int(row["actor_id"])
            db.execute("DELETE FROM pending_grants WHERE username_lower = ?", (clean.lower(),))
        ent = self.grant_manual(actor_id, int(tg_id), sku, days=days, now=ts)
        with self._tx() as db:
            self._audit(db, actor_id, "pending_grant_claimed", ts, ent_id=ent.id,
                        detail={"tg_id": int(tg_id), "username": clean.lower(), "sku": sku, "days": days})
        return ent

    def attach_b2b_chat(self, owner_id: int, chat_id: int, now: float | None = None) -> Entitlement:
        if chat_id >= 0:
            raise ValueError("Укажите идентификатор беседы (отрицательный chat_id).")
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            b2b = self._active_ent_in(db, "user", owner_id, ts)
            if b2b is None or b2b.plan not in ("b2b_start", "b2b_pro"):
                raise ValueError("Нужна активная подписка B2B.")
            existing = self._active_ent_in(db, "chat", chat_id, ts)
            if existing is not None:
                if existing.payer_id == owner_id:
                    return existing
                raise ValueError("Эта беседа уже подключена к другому тарифу B2B.")
            cnt = db.execute(
                "SELECT COUNT(*) FROM entitlements WHERE scope = 'chat' AND payer_id = ? AND active = 1 AND valid_until > ?",
                (int(owner_id), ts),
            ).fetchone()[0]
            if int(cnt) >= b2b.chat_cap:
                raise ValueError(f"Достигнут лимит бесед/каналов для {PLAN_TITLES[b2b.plan]} ({b2b.chat_cap}).")
            cur = db.execute(
                """INSERT INTO entitlements (
                       scope, scope_id, plan, payer_id, order_id, valid_from, valid_until, active,
                       trip_cap, unique_route_cap, chat_cap, deep_credits, branding_text,
                       branding_logo_path, created_at, updated_at
                   ) VALUES ('chat', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?, ?, ?)""",
                (int(chat_id), b2b.plan, int(owner_id), b2b.order_id, ts, b2b.valid_until,
                 b2b.trip_cap, b2b.unique_route_cap, b2b.chat_cap, b2b.branding_text,
                 b2b.branding_logo_path, ts, ts),
            )
            ent_id = int(cur.lastrowid)
            self._audit(db, owner_id, "b2b_chat_attached", ts, ent_id=ent_id, detail={"chat_id": chat_id})
            return self._row_ent(db.execute("SELECT * FROM entitlements WHERE id = ?", (ent_id,)).fetchone())

    def detach_b2b_chat(self, owner_id: int, chat_id: int, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? "
                "WHERE scope = 'chat' AND scope_id = ? AND payer_id = ? AND active = 1",
                (ts, int(chat_id), int(owner_id)),
            )
            if cur.rowcount > 0:
                self._audit(db, owner_id, "b2b_chat_detached", ts, detail={"chat_id": chat_id})
                return True
            return False

    def list_b2b_chats(self, owner_id: int, now: float | None = None) -> list[Entitlement]:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'chat' AND payer_id = ? "
                "AND active = 1 AND valid_until > ? ORDER BY id",
                (int(owner_id), ts),
            ).fetchall()
            return [self._row_ent(r) for r in rows]

    def set_branding(self, owner_id: int, text: str | None, now: float | None = None) -> str:
        clean = sanitize_branding(text)
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            b2b = self._active_ent_in(db, "user", owner_id, ts)
            if b2b is None or b2b.plan not in ("b2b_start", "b2b_pro"):
                raise ValueError("Подпись бренда доступна на тарифах B2B.")
            db.execute(
                "UPDATE entitlements SET branding_text = ?, updated_at = ? "
                "WHERE payer_id = ? AND scope IN ('user', 'chat') AND active = 1",
                (clean or None, ts, int(owner_id)),
            )
            self._audit(db, owner_id, "branding_updated", ts, ent_id=b2b.id, detail={"text": clean})
        return clean

    def mark_b2b_canceled(self, owner_id: int, now: float | None = None) -> Entitlement | None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            b2b = self._active_ent_in(db, "user", owner_id, ts)
            if b2b is None or b2b.plan not in ("b2b_start", "b2b_pro"):
                return None
            db.execute(
                "UPDATE entitlements SET canceled_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, b2b.id),
            )
            self._audit(db, owner_id, "b2b_canceled", ts, ent_id=b2b.id)
            return self._row_ent(db.execute("SELECT * FROM entitlements WHERE id = ?", (b2b.id,)).fetchone())

    def effective_for_user(self, tg_id: int, now: float | None = None) -> EffectiveTier:
        admins = getattr(self.s, "tg_allowed_ids", set()) or set()
        if int(tg_id) in admins:
            return tier_for_admin(settings=self.s, payer_id=int(tg_id))
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            b2b = self._active_ent_in(db, "user", tg_id, ts)
            if b2b is not None:
                return tier_for_plan(
                    b2b.plan, settings=self.s, branding_text=b2b.branding_text,
                    payer_id=b2b.payer_id, valid_until=b2b.valid_until,
                    trip_cap=b2b.trip_cap, unique_route_cap=b2b.unique_route_cap, chat_cap=b2b.chat_cap,
                )
            has_solo = db.execute(
                "SELECT 1 FROM entitlements WHERE scope = 'sub' AND payer_id = ? "
                "AND active = 1 AND valid_until > ? LIMIT 1",
                (int(tg_id), ts),
            ).fetchone()
            if has_solo is not None:
                base = tier_for_plan("free", settings=self.s)
                return EffectiveTier(
                    **{**base.__dict__, "daily_search_limit": 30}
                )
        return tier_for_plan("free", settings=self.s)

    def effective_for_sub(self, sub_id: int, chat_id: int, owner_id: int | None = None,
                          now: float | None = None) -> EffectiveTier:
        ts = time.time() if now is None else float(now)
        admins = getattr(self.s, "tg_allowed_ids", set()) or set()
        if (owner_id is not None and int(owner_id) in admins) or int(chat_id) in admins:
            return tier_for_admin(settings=self.s, payer_id=owner_id or int(chat_id))
        with self._tx(write=False) as db:
            chat_ent = self._active_ent_in(db, "chat", chat_id, ts) if chat_id < 0 else None
            sub_ent = self._active_ent_in(db, "sub", sub_id, ts)
            user_ent = self._active_ent_in(db, "user", owner_id if owner_id is not None else chat_id, ts)
            if chat_ent is not None:
                return tier_for_plan(
                    chat_ent.plan, settings=self.s, branding_text=chat_ent.branding_text,
                    payer_id=chat_ent.payer_id, valid_until=chat_ent.valid_until,
                    trip_cap=chat_ent.trip_cap, unique_route_cap=chat_ent.unique_route_cap, chat_cap=chat_ent.chat_cap,
                )
            if sub_ent is not None:
                return tier_for_plan(
                    sub_ent.plan, settings=self.s, branding_text=sub_ent.branding_text,
                    payer_id=sub_ent.payer_id, valid_until=sub_ent.valid_until,
                )
            if user_ent is not None:
                return tier_for_plan(
                    user_ent.plan, settings=self.s, branding_text=user_ent.branding_text,
                    payer_id=user_ent.payer_id, valid_until=user_ent.valid_until,
                    trip_cap=user_ent.trip_cap, unique_route_cap=user_ent.unique_route_cap, chat_cap=user_ent.chat_cap,
                )
        return tier_for_plan("free", settings=self.s)

    def paid_personal_slots(self, tg_id: int, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        admins = getattr(self.s, "tg_allowed_ids", set()) or set()
        if int(tg_id) in admins:
            return ADMIN_UNLIMITED
        with self._tx(write=False) as db:
            user_ent = self._active_ent_in(db, "user", tg_id, ts)
            if user_ent is not None:
                if user_ent.plan == "b2b_pro":
                    return 10
                if user_ent.plan == "b2b_start":
                    return 5
                if user_ent.plan == "plus":
                    free_subs = max(1, int(getattr(self.s, "billing_free_subs", 1) or 1))
                    return max(0, user_ent.trip_cap - free_subs)
            row = db.execute(
                "SELECT COUNT(*) FROM entitlements WHERE scope = 'sub' AND payer_id = ? "
                "AND plan = 'trip_solo' AND active = 1 AND valid_until > ?",
                (int(tg_id), ts),
            ).fetchone()
            return int(row[0]) if row else 0

    def group_limit_for_chat(
        self,
        chat_id: int,
        active_sub_ids: list[int],
        now: float | None = None,
        *,
        owner_id: int | None = None,
    ) -> int:
        """Лимит активных поездок в беседе: 1 на Free, до 3 с Plus, либо B2B trip_cap."""
        ts = time.time() if now is None else float(now)
        free_grp = max(1, int(getattr(self.s, "billing_free_group_trips", 1) or 1))
        admins = getattr(self.s, "tg_allowed_ids", set()) or set()
        if owner_id is not None and int(owner_id) in admins:
            return ADMIN_UNLIMITED
        with self._tx(write=False) as db:
            chat_ent = self._active_ent_in(db, "chat", chat_id, ts)
            if chat_ent is not None:
                return chat_ent.trip_cap
            if owner_id is not None:
                owner_ent = self._active_ent_in(db, "user", owner_id, ts)
                if owner_ent is not None:
                    if owner_ent.plan in ("b2b_start", "b2b_pro"):
                        return owner_ent.trip_cap
                    if owner_ent.plan == "plus":
                        return max(free_grp, owner_ent.chat_cap)
            paid = 0
            if active_sub_ids:
                placeholders = ",".join("?" for _ in active_sub_ids)
                paid = int(
                    db.execute(
                        f"SELECT COUNT(*) FROM entitlements WHERE scope = 'sub' AND scope_id IN ({placeholders}) "
                        "AND plan = 'trip_group' AND active = 1 AND valid_until > ?",
                        (*active_sub_ids, ts),
                    ).fetchone()[0]
                )
            return min(5, free_grp + paid)

    def consume_deep_search(self, tg_id: int, daily_limit: int, *, sub_ids: tuple[int, ...] = (),
                            now: float | None = None) -> bool:
        """Сначала списывает суточный лимит глубокого поиска, затем пакетные deep_credits."""
        admins = getattr(self.s, "tg_allowed_ids", set()) or set()
        if int(tg_id) in admins:
            return True
        ts = time.time() if now is None else float(now)
        day = _day_str(ts)
        with self._tx() as db:
            row = db.execute("SELECT deep_used FROM daily_quotas WHERE tg_id = ? AND day = ?",
                             (int(tg_id), day)).fetchone()
            used = int(row["deep_used"]) if row else 0
            if used < daily_limit:
                db.execute(
                    "INSERT INTO daily_quotas (tg_id, day, deep_used) VALUES (?, ?, ?) "
                    "ON CONFLICT(tg_id, day) DO UPDATE SET deep_used = excluded.deep_used",
                    (int(tg_id), day, used + 1),
                )
                return True
            if sub_ids:
                placeholders = ",".join("?" for _ in sub_ids)
                ent = db.execute(
                    f"SELECT id FROM entitlements WHERE scope = 'sub' AND scope_id IN ({placeholders}) "
                    "AND active = 1 AND valid_until > ? AND deep_credits > 0 ORDER BY valid_until ASC LIMIT 1",
                    (*sub_ids, ts),
                ).fetchone()
            else:
                ent = db.execute(
                    "SELECT id FROM entitlements WHERE scope = 'sub' AND payer_id = ? "
                    "AND active = 1 AND valid_until > ? AND deep_credits > 0 ORDER BY valid_until ASC LIMIT 1",
                    (int(tg_id), ts),
                ).fetchone()
            if ent is not None:
                db.execute("UPDATE entitlements SET deep_credits = deep_credits - 1, updated_at = ? WHERE id = ?",
                           (ts, ent["id"]))
                return True
            return False

    def refund_daily_deep(self, tg_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        day = _day_str(ts)
        with self._tx() as db:
            db.execute(
                "UPDATE daily_quotas SET deep_used = MAX(deep_used - 1, 0) WHERE tg_id = ? AND day = ?",
                (int(tg_id), day),
            )

    def record_check_result(self, sub_id: int, ok: bool, now: float | None = None) -> bool:
        """Гарантия первого дня (24ч): True означает «пора предложить автовозврат»."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND scope_id = ? AND active = 1",
                (int(sub_id),),
            ).fetchone()
            if row is None:
                return False
            if ok:
                if row["first_ok_check_at"] is None:
                    db.execute("UPDATE entitlements SET first_ok_check_at = ?, updated_at = ? WHERE id = ?",
                               (ts, ts, row["id"]))
                return False
            if (
                row["first_ok_check_at"] is None
                and row["refund_offered_at"] is None
                and (ts - float(row["valid_from"])) >= DAY_SECONDS
            ):
                db.execute("UPDATE entitlements SET refund_offered_at = ?, updated_at = ? WHERE id = ?",
                           (ts, ts, row["id"]))
                return True
            return False

    def b2b_enabled(self) -> bool:
        return False  # Продажа тарифа закрыта, архивные записи сохранены.

    def alert_min_pct_for_sub(self, sub_id: int, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            row = db.execute(
                "SELECT min_pct FROM sub_alert_settings WHERE sub_id = ?",
                (int(sub_id),),
            ).fetchone()
            if row is not None and int(row["min_pct"]) in (3, 5, 10):
                return int(row["min_pct"])
            ent = self._active_ent_in(db, "sub", sub_id, ts)
            if ent is None or ent.alert_min_pct not in (3, 5, 10):
                return 3
            return ent.alert_min_pct

    def set_alert_min_pct(
        self,
        sub_id: int,
        pct: int,
        now: float | None = None,
        *,
        chat_id: int | None = None,
        owner_id: int | None = None,
    ) -> int:
        if pct not in (3, 5, 10):
            raise ValueError("Выберите порог: 3%, 5% или 10%.")
        ts = time.time() if now is None else float(now)
        if chat_id is not None or owner_id is not None:
            tier = self.effective_for_sub(sub_id, chat_id or 0, owner_id=owner_id, now=ts)
            if not tier.allow_price_changes_mode:
                raise ValueError("Настройка порога 3 / 5 / 10% доступна в Aviaticket Plus.")
        with self._tx() as db:
            ent = self._active_ent_in(db, "sub", sub_id, ts)
            if chat_id is None and owner_id is None and ent is None:
                raise ValueError("Настройка порога 3 / 5 / 10% доступна в Aviaticket Plus.")
            if ent is not None:
                db.execute(
                    "UPDATE entitlements SET alert_min_pct = ?, updated_at = ? WHERE id = ?",
                    (int(pct), ts, ent.id),
                )
            db.execute(
                "INSERT INTO sub_alert_settings (sub_id, min_pct, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(sub_id) DO UPDATE SET min_pct = excluded.min_pct, updated_at = excluded.updated_at",
                (int(sub_id), int(pct), ts),
            )
            return int(pct)

    def pending_refund_offers(self, now: float | None = None) -> list[tuple[Entitlement, Order]]:
        """Активные Trip Pass ≥24 ч без единой успешной проверки и ещё без предложения возврата."""
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND active = 1 "
                "AND first_ok_check_at IS NULL AND refund_offered_at IS NULL "
                "AND order_id IS NOT NULL AND valid_from <= ?",
                (ts - DAY_SECONDS,),
            ).fetchall()
            out: list[tuple[Entitlement, Order]] = []
            for r in rows:
                ent = self._row_ent(r)
                ord_row = db.execute(
                    "SELECT * FROM payment_orders WHERE id = ? AND status = 'paid'",
                    (ent.order_id,),
                ).fetchone()
                if ord_row is not None:
                    out.append((ent, self._row_order(ord_row)))
            return out

    def mark_refund_offered(self, ent_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute("UPDATE entitlements SET refund_offered_at = ?, updated_at = ? WHERE id = ?",
                       (ts, ts, int(ent_id)))

    def buyer_reminders_due(self, now: float | None = None) -> list[Entitlement]:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND plan = 'trip_group' "
                "AND active = 1 AND valid_until > ? "
                "AND (last_buyer_reminder_at IS NULL OR last_buyer_reminder_at <= ?)",
                (ts, ts - DAY_SECONDS),
            ).fetchall()
            return [self._row_ent(r) for r in rows]

    def mark_buyer_reminder(self, ent_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute("UPDATE entitlements SET last_buyer_reminder_at = ?, updated_at = ? WHERE id = ?",
                       (ts, ts, int(ent_id)))

    def export_b2b_csv(self, owner_id: int, subs_store: Any, group_store: Any | None = None,
                       now: float | None = None) -> tuple[bytes, int]:
        """Экспорт активных поездок владельца B2B в UTF-8 CSV (с BOM для Excel)."""
        ts = time.time() if now is None else float(now)
        chats = [c.scope_id for c in self.list_b2b_chats(owner_id, ts)]
        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "sub_id", "chat_id", "origin", "destination", "depart", "return_date",
            "adults", "bought", "flight_filter", "last_price", "min_price",
        ])
        count = 0
        all_subs = subs_store.list_all_active() if subs_store is not None else []
        chat_set = set(chats)
        for sub in all_subs:
            if sub.chat_id != owner_id and sub.chat_id not in chat_set:
                continue
            bought = 0
            if group_store is not None and sub.chat_id < 0:
                trip = group_store.get(sub.id)
                if trip is not None:
                    bought = len(trip.buyers)
            lp = subs_store.last_price(sub.id)
            writer.writerow([
                sub.id, sub.chat_id, sub.origin, sub.destination,
                sub.depart.isoformat(), sub.return_date.isoformat() if sub.return_date else "",
                sub.adults, bought, sub.flight_filter,
                lp[0] if lp else "", sub.min_price or "",
            ])
            count += 1
        return ("\ufeff" + buf.getvalue()).encode("utf-8"), count

    def expiring_soon(self, now: float | None = None, warn_window: float = 7 * DAY_SECONDS) -> list[Entitlement]:
        ts = time.time() if now is None else float(now)
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM entitlements WHERE scope = 'sub' AND active = 1 "
                "AND expiry_warned_at IS NULL AND valid_until > ? AND valid_until <= ?",
                (ts, ts + warn_window),
            ).fetchall()
            return [self._row_ent(r) for r in rows]

    def mark_expiry_warned(self, ent_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute("UPDATE entitlements SET expiry_warned_at = ?, updated_at = ? WHERE id = ?",
                       (ts, ts, int(ent_id)))

    def migrate_chat(self, old_chat_id: int, new_chat_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute(
                "UPDATE entitlements SET scope_id = ?, updated_at = ? WHERE scope = 'chat' AND scope_id = ?",
                (int(new_chat_id), ts, int(old_chat_id)),
            )
            db.execute(
                "UPDATE payment_orders SET target_chat_id = ? WHERE target_chat_id = ?",
                (int(new_chat_id), int(old_chat_id)),
            )

    def add_waitlist(self, tg_id: int, plan: str, username: str | None = None,
                     note: str | None = None, now: float | None = None) -> None:
        if plan not in ("b2b_start", "b2b_pro"):
            raise ValueError("Неизвестный тариф.")
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute(
                "INSERT INTO b2b_waitlist (tg_id, plan, username, note, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tg_id) DO UPDATE SET plan = excluded.plan, username = excluded.username, "
                "note = COALESCE(excluded.note, note), created_at = excluded.created_at",
                (int(tg_id), plan, username, note, ts),
            )

    def list_waitlist(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._tx(write=False) as db:
            rows = db.execute(
                "SELECT tg_id, plan, username, note, created_at, notified_at "
                "FROM b2b_waitlist ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def check_unique_route_cap(ent: EffectiveTier, existing_keys: set[str], new_key: str) -> bool:
        if new_key in existing_keys:
            return True
        return len(existing_keys) < ent.unique_route_cap

    def stats_summary(
        self,
        now: float | None = None,
        *,
        checks_day: int = 0,
        cap_day: int = 1440,
        uniq_routes: int = 0,
        total_routes: int = 0,
        ff_count: int = 0,
        sub_count: int = 0,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        star_usd = float(getattr(self.s, "billing_star_usd", DEFAULT_STAR_USD) or DEFAULT_STAR_USD)
        reserve_pct = float(getattr(self.s, "billing_refund_reserve_pct", DEFAULT_REFUND_RESERVE_PCT) or 0.0)
        stop_pct = float(getattr(self.s, "billing_capacity_stop_pct", 75.0) or 75.0)
        pro_cap = self._cap_for("b2b_pro") or 4

        with self._tx(write=False) as db:
            def _rev(since: float) -> tuple[int, int]:
                r = db.execute(
                    "SELECT COALESCE(SUM(stars_amount), 0), COUNT(*) FROM payment_orders "
                    "WHERE status = 'paid' AND paid_at >= ?",
                    (since,),
                ).fetchone()
                return int(r[0]), int(r[1])

            rev_24h, cnt_24h = _rev(ts - DAY_SECONDS)
            rev_7d, cnt_7d = _rev(ts - 7 * DAY_SECONDS)
            rev_30d, cnt_30d = _rev(ts - 30 * DAY_SECONDS)
            ref_r = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(stars_amount), 0) FROM payment_orders "
                "WHERE status = 'refunded' AND refunded_at >= ?",
                (ts - 30 * DAY_SECONDS,),
            ).fetchone()
            ref_30d, ref_stars = int(ref_r[0]), int(ref_r[1])

            by_sku: dict[str, tuple[int, int]] = {}
            for r in db.execute(
                "SELECT sku, COUNT(*), COALESCE(SUM(stars_amount), 0) FROM payment_orders "
                "WHERE status = 'paid' AND paid_at >= ? GROUP BY sku",
                (ts - 30 * DAY_SECONDS,),
            ):
                by_sku[r[0]] = (int(r[1]), int(r[2]))

            avail = int(db.execute(
                "SELECT COALESCE(SUM(stars_amount), 0) FROM payment_orders "
                "WHERE status = 'paid' AND paid_at <= ?",
                (ts - HOLD_SECONDS,),
            ).fetchone()[0])
            hold = int(db.execute(
                "SELECT COALESCE(SUM(stars_amount), 0) FROM payment_orders "
                "WHERE status = 'paid' AND paid_at > ?",
                (ts - HOLD_SECONDS,),
            ).fetchone()[0])
            plus_active = self._count_active_b2b_in(db, "plus", ts)
            b2bs_active = self._count_active_b2b_in(db, "b2b_start", ts)
            b2bp_active = self._count_active_b2b_in(db, "b2b_pro", ts)
            wl_cnt = int(db.execute("SELECT COUNT(*) FROM b2b_waitlist").fetchone()[0])

        reserve_stars = int(round(rev_30d * reserve_pct / 100.0))
        net_30d_usd = max(0.0, (rev_30d - reserve_stars) * star_usd)
        srv_pct = min(100.0, (net_30d_usd / SERVER_GOAL_USD) * 100.0) if SERVER_GOAL_USD else 100.0
        ph_pct = min(100.0, (max(0.0, net_30d_usd - SERVER_GOAL_USD) / PHONE_GOAL_USD) * 100.0)
        load_pct = (checks_day / cap_day * 100.0) if cap_day > 0 else 0.0
        dedup_pct = ((1.0 - uniq_routes / total_routes) * 100.0) if total_routes > 0 else 0.0
        ff_pct = (ff_count / sub_count * 100.0) if sub_count > 0 else 0.0
        gate_closed = (pro_cap > 0 and b2bp_active >= pro_cap) or load_pct >= stop_pct

        plus_7_cnt, plus_7_stars = by_sku.get("plus_7d", (0, 0))
        plus_30_cnt, plus_30_stars = by_sku.get("plus_30d", (0, 0))
        plus_90_cnt, plus_90_stars = by_sku.get("plus_90d", (0, 0))
        solo_cnt, solo_stars = by_sku.get("trip_solo", (0, 0))
        grp_cnt, grp_stars = by_sku.get("trip_group", (0, 0))
        ext_cnt = sum(by_sku.get(k, (0, 0))[0] for k in ("trip_upgrade", "trip_solo_ext30", "trip_group_ext30"))
        ext_stars = sum(by_sku.get(k, (0, 0))[1] for k in ("trip_upgrade", "trip_solo_ext30", "trip_group_ext30"))

        return {
            "rev_24h": rev_24h, "usd_24h": round(rev_24h * star_usd, 2), "cnt_24h": cnt_24h,
            "rev_7d": rev_7d, "usd_7d": round(rev_7d * star_usd, 2), "cnt_7d": cnt_7d,
            "rev_30d": rev_30d, "usd_30d": round(rev_30d * star_usd, 2), "cnt_30d": cnt_30d,
            "ref_30d": ref_30d, "ref_stars": ref_stars,
            "plus_active": plus_active,
            "plus_7_cnt": plus_7_cnt, "plus_7_stars": plus_7_stars,
            "plus_30_cnt": plus_30_cnt, "plus_30_stars": plus_30_stars,
            "plus_90_cnt": plus_90_cnt, "plus_90_stars": plus_90_stars,
            "solo_cnt": solo_cnt, "solo_stars": solo_stars,
            "grp_cnt": grp_cnt, "grp_stars": grp_stars,
            "ext_cnt": ext_cnt, "ext_stars": ext_stars,
            "b2bs_active": b2bs_active, "b2bs_stars": by_sku.get("b2b_start", (0, 0))[1],
            "b2bp_active": b2bp_active, "b2bp_cap": pro_cap, "b2bp_stars": by_sku.get("b2b_pro", (0, 0))[1],
            "avail_stars": avail, "avail_usd": round(avail * star_usd, 2),
            "hold_stars": hold, "hold_usd": round(hold * star_usd, 2),
            "reserve_stars": reserve_stars,
            "srv_pct": round(srv_pct), "ph_pct": round(ph_pct),
            "checks_day": checks_day, "cap_day": cap_day, "load_pct": round(load_pct),
            "uniq_routes": uniq_routes, "dedup_pct": round(dedup_pct), "ff_pct": round(ff_pct),
            "gate_closed": gate_closed, "wl_cnt": wl_cnt,
            "b2b_enabled": self.b2b_enabled(),
        }


# --- Тексты экранов, оферты и поддержки (из docs/monetization/copy-and-legal.md) ---

def paysupport_text(user_id: int, support_contact: str = "", *, include_b2b: bool = False) -> str:
    contact = escape(support_contact.strip()) if support_contact.strip() else "владельцу бота"
    b2b_line = (
        "\n• Подписку <b>B2B</b> можно отменить в любой момент в /b2b — следующее списание не произойдёт, "
        "доступ сохранится до конца оплаченного периода."
        if include_b2b
        else ""
    )
    return (
        "<b>Поддержка оплат · Aviaticket</b>\n\n"
        "Оплата в боте проходит через <b>Telegram Stars (⭐)</b>.\n\n"
        "<b>Как получить помощь или запросить возврат:</b>\n"
        "1. Найдите ID оплаты в квитанции бота (или откройте <i>Настройки Telegram → Мои звёзды</i>).\n"
        f"2. Напишите {contact} — укажите ваш Telegram ID (<code>{int(user_id)}</code>), "
        "ID оплаты и суть вопроса.\n\n"
        "<b>Коротко о возвратах:</b>\n"
        "• <b>Aviaticket Plus</b> — разовый доступ на 7 / 30 / 90 дней без автосписаний.\n"
        "• Если произошёл технический сбой или доступ не активировался — напишите в поддержку с ID оплаты, разберём вручную."
        f"{b2b_line}\n\n"
        "Условия сервиса: /terms"
    )


def terms_text(*, include_b2b: bool = False) -> str:
    b2b_line = (
        "\n• <b>B2B Старт / Про</b> — подписка на 30 дней с автоматическим продлением через Telegram Stars "
        "до отмены пользователем в /b2b."
        if include_b2b
        else ""
    )
    return (
        "<b>Условия использования и оплаты · Aviaticket</b>\n\n"
        "<b>1. Что это за сервис</b>\n"
        "Aviaticket — сервис поиска, мониторинга и аналитики цен на авиабилеты в Telegram, включая "
        "совместное отслеживание поездок в беседах. Сервис <b>не продаёт авиабилеты</b>, не является "
        "авиакомпанией, агентством или платёжным посредником при покупке билетов.\n\n"
        "<b>2. Источники и точность данных</b>\n"
        "Цены, расписание и условия багажа собираются из доступных на момент проверки сторонних источников "
        "и могут меняться на сайте продавца без предупреждения. Сервис <b>не гарантирует</b> непрерывную "
        "доступность каждого отдельного источника, полноту выдачи или дальнейшее снижение/рост цены. "
        "Советы «брать или ждать» и графики — это справочная аналитика по прошлым наблюдениям, "
        "а не финансовая рекомендация.\n\n"
        "<b>3. Тарифы и оплата в Telegram Stars</b>\n"
        "• <b>Aviaticket Plus (7 / 30 / 90 дней)</b> — разовый платный доступ на выбранный срок без автопродления. "
        "При повторной покупке срок суммируется. Включает быстрый поиск без ограничений, до 15 глубоких поисков в день, "
        "до 5 отслеживаний с закреплением конкретного рейса и приоритетными проверками (30–60 мин), "
        "историю цен за 30 дней и прогноз снижения цены при наличии данных, а также до 3 общих отслеживаний в беседе и выбор порога 3 / 5 / 10%."
        f"{b2b_line}\n\n"
        "<b>4. Возвраты</b>\n"
        "Обращения по возвратам рассматриваются индивидуально через /paysupport.\n\n"
        "<b>5. Изменения условий и лимитов</b>\n"
        "Мы можем обновлять тарифы и технические ограничения для поддержания стабильности сервиса; "
        "изменения не отменяют уже оплаченные периоды доступа.\n\n"
        "Поддержка оплат: /paysupport"
    )


def trip_paywall_text(active_route: str | None = None) -> str:
    header = "<b>Лимит бесплатного тарифа: 1 отслеживание</b>\n\n"
    if active_route:
        header += (
            f"Сейчас вы уже следите за <b>{escape(active_route)}</b>. "
            "Можно отключить его или подключить <b>Aviaticket Plus</b> (до 5 отслеживаний одновременно).\n\n"
        )
    return header + (
        "<b>✨ Aviaticket Plus</b> — разово, без автосписаний:\n"
        "• <b>7 дней — 75 ⭐</b> · <b>30 дней — 150 ⭐</b> · <b>90 дней — 350 ⭐</b>\n\n"
        "• до <b>5 отслеживаний</b> сразу + закрепление <b>одного конкретного рейса</b> (по времени вылета)\n"
        "• проверки в 2× чаще — <b>каждые 30–60 мин</b> в приоритете\n"
        "• <b>глубокий поиск</b> (полная загрузка всех вариантов без ранней остановки) + аналитика 30 дн. и прогноз <b>«брать / ждать»</b>"
    )


def flight_filter_paywall_text(route_label: str) -> str:
    return (
        f"<b>Закрепить один конкретный рейс</b>\n{escape(route_label)}\n\n"
        "На бесплатном тарифе бот следит за <b>лучшей ценой среди всех рейсов на выбранную дату</b> "
        "(придёт уведомление, если подешевеет любой подходящий рейс — даже в другое время).\n\n"
        "В <b>Aviaticket Plus</b> можно закрепить именно этот рейс по его времени вылета, вести до 5 отслеживаний сразу, "
        "получать проверки в 2× чаще (30–60 мин), глубокий поиск и прогноз «брать / ждать».\n\n"
        "<i>Разовый доступ без автосписаний: 7 дней — 75 ⭐ · 30 дней — 150 ⭐.</i>"
    )


def deep_search_paywall_text() -> str:
    return (
        "<b>Глубокий поиск — максимум вариантов без ранней остановки</b>\n\n"
        "В обычном быстром поиске бот опрашивает все сайты, но завершает сбор раньше, чтобы ответить за полминуты. "
        "<b>Глубокий поиск</b> ждёт полной загрузки каждого сайта (включая дополнительные страницы выдачи) и доступен в <b>Aviaticket Plus</b>.\n\n"
        "Вместе с ним откроются:\n"
        "• быстрый поиск без ограничений и до <b>15 глубоких поисков</b> в день\n"
        "• до <b>5 отслеживаний</b> + закрепление конкретного рейса (проверки каждые 30–60 мин)\n"
        "• история за <b>30 дней</b>, лучший сайт и прогноз <b>«брать или ждать»</b>"
    )


def history_teaser_text() -> str:
    return (
        "🔒 <i>На бесплатном тарифе показаны последние 7 дней.\n"
        "В <b>Plus</b>: история за 30 дней, прогноз «брать или ждать» и сайт, где маршрут обычно дешевле.</i>"
    )


def group_paywall_text(active_route: str, adults: int, *, include_b2b: bool = False) -> str:
    text = (
        "<b>В беседе уже идёт 1 бесплатное отслеживание</b>\n"
        f"Сейчас: <b>{escape(active_route)}</b>\n\n"
        "С <b>Aviaticket Plus</b> можно закинуть в беседу до <b>3 общих отслеживаний</b> одновременно, "
        "выбирать порог уведомлений <b>3 / 5 / 10%</b> и получать проверки в 2× чаще.\n\n"
        "<i>Разовый доступ без автосписаний: 7 дней — 75 ⭐ · 30 дней — 150 ⭐.</i>"
    )
    if include_b2b:
        text += "\n\nДля организаторов туров и каналов — тарифы <b>B2B</b> от 1 000 ⭐ / 30 дн."
    return text


def upgrade_paywall_text(route_label: str) -> str:
    return (
        "<b>У вас уже оплачен личный Trip Pass (100 ⭐)</b>\n"
        f"{escape(route_label)}\n\n"
        "При переносе в беседу повторно платить не нужно — достаточно доплатить разницу <b>150 ⭐</b>:\n"
        "• <b>Глубокий поиск:</b> +5 доп. (всего 10 на поездку)\n"
        "• <b>Отслеживание:</b> проверки каждые 30–60 мин и выбранный вылет для всей компании\n"
        "• <b>В беседе:</b> выбор порога уведомлений 3 / 5 / 10% для всех участников"
    )


def b2b_storefront_text() -> str:
    return (
        "🏢 <b>Aviaticket для организаторов, туров и каналов</b>\n\n"
        "Для тех, кто ведёт несколько поездок сразу: авторские туры, клубы, ретриты и тревел-каналы. "
        "Оплата в <b>Telegram Stars</b> за минуту.\n\n"
        "<b>Старт — 1 000 ⭐ / 30 дн.</b>\n"
        "• <b>Поиск:</b> 40 в сутки\n"
        "• <b>Глубокий поиск:</b> 10 в сутки\n"
        "• <b>Отслеживание:</b> до 5 личных поездок, выбор одного нужного вылета, проверки каждые 30–60 мин (высший приоритет)\n"
        "• <b>В беседах:</b> до 10 поездок в 1 беседе/канале, подпись бренда, сводка /b2b и экспорт CSV\n\n"
        "<b>Про — 2 500 ⭐ / 30 дн.</b>\n"
        "• <b>Поиск:</b> 80 в сутки\n"
        "• <b>Глубокий поиск:</b> 25 в сутки\n"
        "• <b>Отслеживание:</b> до 10 личных поездок, выбор одного нужного вылета, проверки каждые 20–45 мин (высший приоритет)\n"
        "• <b>В беседах:</b> до 25 поездок (до 20 уник. маршрутов) в 3 беседах/каналах, бренд и экспорт CSV\n\n"
        "<i>Подписка продлевается каждые 30 дней. Отмена в любой момент одной кнопкой в /b2b.</i>"
    )


def b2b_cabinet_text(ent: Entitlement, *, chats_used: int = 0, active_trips: int = 0,
                     unique_routes: int = 0) -> str:
    status = "отменено (доступ до конца срока)" if ent.canceled_at else "активно"
    brand = escape(ent.branding_text) if ent.branding_text else "не задана"
    until = _fmt_date(ent.valid_until)
    return (
        f"🏢 <b>Ваш тариф: {escape(PLAN_TITLES.get(ent.plan, ent.plan))}</b>\n"
        f"Статус: {status} · до <b>{until}</b>\n\n"
        "Использовано:\n"
        f"• Поездок: <b>{active_trips} / {ent.trip_cap}</b>\n"
        f"• Уникальных маршрутов: <b>{unique_routes} / {ent.unique_route_cap}</b>\n"
        f"• Подключённых бесед/каналов: <b>{chats_used} / {ent.chat_cap}</b>\n"
        f"• Подпись в карточках: <code>{brand}</code>\n\n"
        f"<i>При отмене автопродления доступ сохраняется до {until}.</i>"
    )


def refund_offer_text(route_label: str, stars: int) -> str:
    return (
        "⚠️ <b>Не удалось выполнить ни одной успешной проверки за 24 часа</b>\n"
        f"{escape(route_label)}\n\n"
        "Сейчас источники временно недоступны или требуют ручной проверки. "
        f"Мы можем вернуть оплаченные <b>{stars} ⭐</b> на ваш баланс в Telegram."
    )


def all_bought_prompt_text(route_label: str, count: int, adults: int) -> str:
    return (
        f"🎉 <b>Все билеты куплены ({count} из {adults})!</b>\n"
        f"{escape(route_label)}\n\n"
        "Остановить отслеживание цены, чтобы бот не присылал лишние уведомления?"
    )


def format_stars_admin(s: dict[str, Any]) -> str:
    srv_bar = _progress_bar(s.get("srv_pct", 0))
    ph_bar = _progress_bar(s.get("ph_pct", 0))
    return (
        "💰 <b>Звёзды и тарифы</b>\n\n"
        "Выручка:\n"
        f"• 24 ч: <b>{s['rev_24h']} ⭐</b> (${s['usd_24h']:.2f}) · оплат: {s['cnt_24h']}\n"
        f"• 7 дн.: <b>{s['rev_7d']} ⭐</b> (${s['usd_7d']:.2f}) · оплат: {s['cnt_7d']}\n"
        f"• 30 дн.: <b>{s['rev_30d']} ⭐</b> (${s['usd_30d']:.2f}) · "
        f"возвратов: {s['ref_30d']} ({s['ref_stars']} ⭐)\n\n"
        "По тарифам (30 дн.):\n"
        f"• Plus активных: <b>{s.get('plus_active', 0)}</b>\n"
        f"  — 7 дн.: {s.get('plus_7_cnt', 0)} ({s.get('plus_7_stars', 0)} ⭐)\n"
        f"  — 30 дн.: {s.get('plus_30_cnt', 0)} ({s.get('plus_30_stars', 0)} ⭐)\n"
        f"  — 90 дн.: {s.get('plus_90_cnt', 0)} ({s.get('plus_90_stars', 0)} ⭐)\n"
        "Баланс (оценка по $0.013/⭐):\n"
        f"• Доступно к выводу (&gt;21 дн.): <b>{s['avail_stars']} ⭐</b> (${s['avail_usd']:.2f})\n"
        f"• В холде (≤21 дн.): <b>{s['hold_stars']} ⭐</b> (${s['hold_usd']:.2f})\n"
        f"• Резерв на возвраты (10%): <b>{s['reserve_stars']} ⭐</b>\n\n"
        "Самоокупаемость (30 дн.):\n"
        f"• Серверы ($10): <code>{srv_bar}</code> {s['srv_pct']}%\n"
        f"• +1 телефон ($60 сверх $10 и резерва): <code>{ph_bar}</code> {s['ph_pct']}%\n\n"
        "Нагрузка планировщика:\n"
        f"• Проверок/сут: <b>{s['checks_day']} / {s['cap_day']}</b> ({s['load_pct']}%)\n"
        f"• Уникальных маршрутов: {s['uniq_routes']} (совпадений: {s['dedup_pct']}%)\n"
        f"• Доля flight_filter: {s['ff_pct']}%\n"
    )


def _btn(label: str, data: str, style: str = "") -> dict[str, str]:
    item: dict[str, str] = {"text": label, "callback_data": data}
    if style:
        item["style"] = style
    return item


class BillingService:
    """Асинхронная обёртка Telegram Stars (Bot API) поверх BillingStore."""

    def __init__(self, bot: Any, store: BillingStore) -> None:
        self.bot = bot
        self.store = store
        self.on_group_paid: Callable[[int], Any] | None = None
        self._awaiting_brand: set[int] = set()
        self._awaiting_grant: set[int] = set()

    async def claim_pending_for_user(self, chat_id: int, user: dict[str, Any]) -> None:
        """Если для @username была отложенная выдача Plus — активирует её при первом сообщении."""
        uid = user.get("id")
        uname = user.get("username")
        if not isinstance(uid, int) or not uname:
            return
        try:
            ent = await asyncio.to_thread(self.store.claim_pending_grant, uid, uname)
        except Exception:
            log.exception("ошибка активации отложенного гранта uid=%s", uid)
            return
        if ent is None:
            return
        try:
            await self.bot.send(chat_id, _plus_activated_text(ent, granted=True))
        except Exception:
            log.exception("не удалось уведомить пользователя об активации отложенного гранта uid=%s", uid)

    async def handle_pending_text(self, chat_id: int, user: dict[str, Any], text: str) -> bool:
        uid = int(user.get("id") or chat_id)
        if chat_id < 0:
            return False
        if uid in self._awaiting_grant and uid in self.bot.s.tg_allowed_ids:
            if text.startswith("/"):
                self._awaiting_grant.discard(uid)
                return False
            self._awaiting_grant.discard(uid)
            raw = text.strip().split()[0] if text.strip() else ""
            if not raw:
                await self.bot.send(chat_id, "Отправьте ID или <code>@username</code> пользователя.")
                return True
            await self.show_admin_grant_target(chat_id, uid, raw)
            return True
        if uid not in self._awaiting_brand:
            return False
        if text.startswith("/"):
            self._awaiting_brand.discard(uid)
            return False
        self._awaiting_brand.discard(uid)
        if text.strip().lower() in ("-", "очистить", "убрать"):
            self.store.set_branding(uid, None)
            await self.bot.send(chat_id, "Подпись бренда очищена.")
            return True
        clean = self.store.set_branding(uid, text)
        await self.bot.send(
            chat_id,
            f"✅ Подпись бренда сохранена: <code>{escape(clean)}</code>\n"
            "Она появится в карточках подключённых бесед.",
        )
        return True

    async def run_periodic_tasks(self, now: float | None = None) -> dict[str, int]:
        """Фоновые уведомления биллинга: гарантия 24 ч, окончание 90 дн. и «кто не купил»."""
        ts = time.time() if now is None else float(now)
        sent = {"refund_offers": 0, "expiry_warnings": 0, "buyer_reminders": 0}
        subs = getattr(self.bot, "subs", None)
        if subs is None:
            return sent
        cloud = getattr(self.bot, "cloud", None)
        groups = getattr(cloud, "groups", None) if cloud is not None else None
        gstore = getattr(groups, "store", None) if groups is not None else None
        today = self.bot.dialog.today() if getattr(self.bot, "dialog", None) is not None else date.today()

        for ent, order in self.store.pending_refund_offers(ts):
            sub = subs.get(ent.scope_id)
            if sub is None or not sub.active:
                self.store.mark_refund_offered(ent.id, ts)
                continue
            label = f"{sub.origin} → {sub.destination} · {sub.depart.isoformat()}"
            try:
                await self.bot.send(
                    order.tg_id,
                    refund_offer_text(label, order.stars_amount),
                    reply_markup={
                        "inline_keyboard": [
                            [_btn(f"↩️ Вернуть {order.stars_amount} ⭐", f"pay:refund:{order.id}", "danger")],
                            [_btn("Подождать ещё сутки", f"pay:refund_skip:{order.id}")],
                        ]
                    },
                )
                self.store.mark_refund_offered(ent.id, ts)
                sent["refund_offers"] += 1
            except Exception:
                log.exception("ошибка отправки предложения возврата order=%s", order.id)

        for ent in self.store.expiring_soon(ts):
            sub = subs.get(ent.scope_id)
            if sub is None or not sub.active or sub.depart <= today:
                self.store.mark_expiry_warned(ent.id, ts)
                continue
            if depart_end_ts(sub.depart) - ent.valid_until < 7 * DAY_SECONDS:
                self.store.mark_expiry_warned(ent.id, ts)
                continue
            ext_price = 100 if ent.plan == "trip_group" else 50
            try:
                await self.bot.send(
                    ent.payer_id,
                    f"⏳ <b>Trip Pass заканчивается {_fmt_date(ent.valid_until)}</b>\n"
                    f"{sub.origin} → {sub.destination} · вылет {sub.depart.isoformat()}\n\n"
                    f"Можно продлить ещё на 30 дней за <b>{ext_price} ⭐</b>.",
                    reply_markup={
                        "inline_keyboard": [
                            [_btn(f"Продлить на 30 дн. · {ext_price} ⭐", f"pay:ext:{sub.id}", "success")],
                        ]
                    },
                )
                self.store.mark_expiry_warned(ent.id, ts)
                sent["expiry_warnings"] += 1
            except Exception:
                log.exception("ошибка предупреждения об окончании Trip Pass ent=%s", ent.id)

        if gstore is not None:
            for ent in self.store.buyer_reminders_due(ts):
                trip = gstore.get(ent.scope_id)
                if trip is None or trip.sub.depart < today:
                    continue
                days_left = (trip.sub.depart - today).days
                bought = len(trip.buyers)
                left = trip.sub.adults - bought
                if days_left not in (14, 7, 3) or left <= 0:
                    continue
                price_line = (
                    f"Сейчас: <b>{trip.offer.price:,} ₽</b>".replace(",", " ")
                    if trip.offer
                    else ""
                )
                try:
                    await self.bot.send(
                        trip.sub.chat_id,
                        f"⏰ <b>Напоминание по поездке</b>\n"
                        f"{trip.sub.origin} → {trip.sub.destination} · {trip.sub.depart.isoformat()}\n\n"
                        f"Билеты купили <b>{bought} из {trip.sub.adults}</b> — осталось <b>{left}</b>."
                        + (f"\n{price_line}" if price_line else ""),
                    )
                    self.store.mark_buyer_reminder(ent.id, ts)
                    sent["buyer_reminders"] += 1
                except Exception:
                    log.exception("ошибка напоминания о покупке trip=%s", ent.scope_id)
        return sent

    def _capacity_full(self) -> bool:
        stop_pct = float(getattr(self.bot.s, "billing_capacity_stop_pct", 75.0) or 75.0)
        subs = getattr(self.bot, "subs", None)
        if subs is None:
            return False
        try:
            active = subs.list_all_active() if hasattr(subs, "list_all_active") else []
            if not active:
                return False
            today = self.bot.dialog.today()
            est = 0.0
            for sub in active:
                tier = self.store.effective_for_sub(sub.id, sub.chat_id)
                interval = poll_interval_for_tier(sub.depart, today, tier.poll_intervals)
                est += DAY_SECONDS / max(60, interval)
            return (est / 1440.0 * 100.0) >= stop_pct
        except Exception:
            log.exception("не удалось оценить загрузку планировщика")
            return False

    def is_b2b_open(self, plan: str, now: float | None = None) -> bool:
        cap = self.store._cap_for(plan)
        if cap > 0 and self.store.count_active_b2b(plan, now) >= cap:
            return False
        if plan == "b2b_pro" and self._capacity_full():
            return False
        return True

    def _sub_active(self, sub_id: int) -> bool:
        subs = getattr(self.bot, "subs", None)
        if subs is None:
            return False
        sub = subs.get(sub_id)
        return bool(sub is not None and sub.active and sub.depart >= self.bot.dialog.today())

    async def create_invoice(self, order_id: int) -> str:
        order = self.store.get_order(order_id)
        if order is None:
            raise ValueError("Заказ не найден.")
        if order.invoice_link:
            return order.invoice_link
        spec = SKU_CATALOG[order.sku]
        params: dict[str, Any] = {
            "title": spec.title,
            "description": spec.description,
            "payload": f"{ORDER_PAYLOAD_PREFIX}{order.id}",
            "provider_token": "",
            "currency": "XTR",
            "prices": [{"label": spec.label, "amount": spec.stars}],
        }
        if spec.subscription_period is not None:
            params["subscription_period"] = spec.subscription_period
        link = await self.bot.call("createInvoiceLink", retries=0, **params)
        if not isinstance(link, str) or not link.startswith("https://"):
            raise RuntimeError("Telegram не вернул ссылку на оплату.")
        self.store.set_invoice_link(order.id, link)
        return link

    async def handle_pre_checkout(self, pcq: dict[str, Any]) -> None:
        pcq_id = pcq.get("id")
        if not pcq_id:
            return
        user_id = int((pcq.get("from") or {}).get("id") or 0)
        try:
            ok, err = await asyncio.to_thread(
                self.store.validate_pre_checkout,
                pcq.get("invoice_payload"),
                user_id,
                pcq.get("currency", ""),
                int(pcq.get("total_amount") or 0),
                sub_active_fn=self._sub_active,
                capacity_full=self._capacity_full(),
            )
        except Exception:
            log.exception("ошибка проверки pre_checkout_query")
            ok, err = False, "Не удалось проверить заказ. Попробуйте через минуту — звёзды не списаны."
        params: dict[str, Any] = {"pre_checkout_query_id": pcq_id, "ok": ok}
        if not ok:
            params["error_message"] = err[:195]
        await self.bot.call("answerPreCheckoutQuery", retries=0, **params)

    async def handle_successful_payment(self, msg: dict[str, Any]) -> PaymentOutcome | None:
        sp = msg.get("successful_payment")
        if not sp:
            return None
        user = msg.get("from") or {}
        uid = int(user.get("id") or 0)
        payload = sp.get("invoice_payload")
        charge_id = sp.get("telegram_payment_charge_id") or ""
        provider_id = sp.get("provider_payment_charge_id")
        currency = sp.get("currency", "")
        total_amount = int(sp.get("total_amount") or 0)
        is_recurring = bool(sp.get("is_recurring"))

        dep_ts: float | None = None
        locked: str | None = None
        created_sub_id: int | None = None
        oid = parse_order_id(payload)
        order = self.store.get_order(oid) if oid is not None else None
        if order and order.target_sub_id and getattr(self.bot, "subs", None) is not None:
            sub = self.bot.subs.get(order.target_sub_id)
            if sub is not None:
                dep_ts = depart_end_ts(sub.depart)
                locked = route_key(sub.origin, sub.destination, sub.depart, sub.return_date, sub.adults)
        elif (
            order
            and order.status == "pending"
            and order.target_sub_id is None
            and order.draft_json
            and getattr(self.bot, "subs", None) is not None
        ):
            from .models import Query
            from .subscriptions import criteria_from_json

            d = json.loads(order.draft_json)
            q = Query(
                origin=d["origin"],
                destination=d["destination"],
                depart=date.fromisoformat(d["depart"]),
                return_date=date.fromisoformat(d["return_date"]) if d.get("return_date") else None,
                adults=int(d.get("adults", 1)),
                currency=d.get("currency", "RUB"),
            )
            sub = self.bot.subs.create(
                order.tg_id,
                q,
                d.get("baggage_mode", "any"),
                criteria_from_json(d.get("criteria", "{}")),
                now=time.time(),
                flight_filter=d.get("flight_filter", ""),
            )
            created_sub_id = sub.id
            dep_ts = depart_end_ts(sub.depart)
            locked = route_key(sub.origin, sub.destination, sub.depart, sub.return_date, sub.adults, q.currency)

        def _attach_created_sub(db: sqlite3.Connection, ord_row: Order) -> int | None:
            return created_sub_id

        outcome = await asyncio.to_thread(
            self.store.apply_successful_payment,
            payload, uid, currency, total_amount, charge_id, provider_id,
            depart_ts=dep_ts, locked_route_key=locked, is_recurring=is_recurring,
            on_paid=_attach_created_sub if created_sub_id is not None else None,
        )
        if outcome.already_processed or outcome.needs_refund:
            if created_sub_id is not None and getattr(self.bot, "subs", None) is not None:
                self.bot.subs.deactivate(created_sub_id, uid)
        if outcome.already_processed:
            return outcome
        if outcome.needs_refund and charge_id:
            try:
                await self.bot.call(
                    "refundStarPayment",
                    retries=0,
                    user_id=uid,
                    telegram_payment_charge_id=charge_id,
                )
                if outcome.order is not None:
                    self.store.mark_refunded(outcome.order.id, 0, f"auto:{outcome.reason}")
                await self.bot.send(
                    uid,
                    f"↩️ Оплата не понадобилась ({escape(outcome.reason)}). "
                    f"Звёзды ({total_amount} ⭐) возвращены на ваш баланс.",
                )
            except Exception:
                log.exception("не удалось выполнить автовозврат charge_id=%s", charge_id)
                await self.bot.send(
                    uid,
                    f"⚠️ Возник конфликт при оплате. Напишите в /paysupport и укажите ID оплаты: "
                    f"<code>{escape(_short_charge(charge_id))}</code>.",
                )
            return outcome

        if outcome.order is None or outcome.entitlement is None:
            return outcome

        ent = outcome.entitlement
        paid_order = outcome.order
        until = _fmt_date(ent.valid_until)
        short = _short_charge(paid_order.telegram_payment_charge_id)
        if paid_order.sku in ("plus_7d", "plus_30d", "plus_90d"):
            await self.bot.send(
                uid,
                f"✅ <b>Aviaticket Plus активирован до {until}!</b>\n\n"
                "• <b>Поиск:</b> быстрый без ограничений, до 15 глубоких поисков в день\n"
                "• <b>Отслеживания:</b> до 5 сразу, закрепление одного рейса, проверки каждые 30–60 мин\n"
                "• <b>Аналитика:</b> история за 30 дней, лучший сайт и прогноз «брать или ждать»\n"
                "• <b>В беседе:</b> до 3 общих отслеживаний и выбор порога 3 / 5 / 10%\n\n"
                f"ID оплаты (для /paysupport): <code>{escape(short)}</code>",
            )
        elif paid_order.sku in ("trip_solo", "trip_solo_ext30"):
            await self.bot.send(
                uid,
                f"✅ <b>Trip Pass активирован!</b>\nДействует до <b>{until}</b>\n\n"
                "• <b>Поиск:</b> 30 в сутки\n"
                "• <b>Глубокий поиск:</b> +5 доп. прогонов по всем сайтам\n"
                "• <b>Отслеживание:</b> выбранный вылет и проверки каждые 30–60 мин в приоритете\n\n"
                f"ID оплаты (на случай вопросов в /paysupport): <code>{escape(short)}</code>",
            )
        elif paid_order.sku in ("trip_group", "trip_upgrade", "trip_group_ext30"):
            name = escape((user.get("first_name") or "Участник").strip()[:32])
            await self.bot.send(
                uid,
                f"✅ <b>Trip Pass · Беседа оплачен!</b>\nДействует до <b>{until}</b>\n"
                f"ID оплаты: <code>{escape(short)}</code> · /paysupport",
            )
            if paid_order.target_chat_id and paid_order.target_chat_id < 0:
                await self.bot.send(
                    paid_order.target_chat_id,
                    f"✨ <b>Trip Pass · Беседа включён!</b>\n"
                    f"Оплатил: {name} · действует до <b>{until}</b>\n\n"
                    "• <b>Глубокий поиск:</b> +10 доп. на поездку\n"
                    "• <b>Отслеживание:</b> проверки каждые 30–60 мин в приоритете и выбранный вылет\n"
                    "• <b>В беседе:</b> выбор порога уведомлений 3 / 5 / 10%",
                )
            if self.on_group_paid and paid_order.target_sub_id:
                try:
                    await self.on_group_paid(paid_order.target_sub_id)
                except Exception:
                    log.exception("ошибка обновления карточки после оплаты sub_id=%s", paid_order.target_sub_id)
        elif paid_order.sku in ("b2b_start", "b2b_pro"):
            await self.bot.send(
                uid,
                f"✅ <b>Подписка «{escape(PLAN_TITLES[ent.plan])}» активна до {until}</b>\n\n"
                "Управление поездками, подписью бренда, экспортом CSV и отменой автопродления — в /b2b.\n"
                f"ID оплаты: <code>{escape(short)}</code>",
            )
        return outcome

    async def refund_order(self, order_id: int, actor_id: int, *, force: bool = False) -> tuple[bool, str]:
        order = self.store.get_order(order_id)
        if order is None:
            return False, "Заказ не найден."
        if order.status == "refunded":
            return False, "Возврат по этому заказу уже выполнен."
        if order.status != "paid" or not order.telegram_payment_charge_id:
            return False, "Заказ не оплачен."
        if not force:
            if order.target_sub_id is None:
                return False, "Автоматический возврат доступен только для Trip Pass."
            ent = self.store.active_entitlement_for_sub(order.target_sub_id)
            if ent is None or ent.first_ok_check_at is not None or (time.time() - ent.valid_from) < DAY_SECONDS:
                return False, (
                    "По этой оплате бот уже выполнял проверки цен, поэтому автоматический возврат недоступен. "
                    "Обратитесь в /paysupport."
                )
        await self.bot.call(
            "refundStarPayment",
            retries=0,
            user_id=order.tg_id,
            telegram_payment_charge_id=order.telegram_payment_charge_id,
        )
        self.store.mark_refunded(order.id, actor_id, "admin_refund" if force else "guarantee_24h")
        short = _short_charge(order.telegram_payment_charge_id)
        return True, (
            f"↩️ <b>Возврат выполнен: {order.stars_amount} ⭐</b>\n"
            f"Оплата <code>{escape(short)}</code> отменена, звёзды вернутся на ваш баланс в Telegram."
        )

    async def cancel_b2b_renewal(self, tg_id: int) -> tuple[bool, str]:
        ent = self.store.active_b2b_for_user(tg_id)
        if ent is None:
            return False, "Активной подписки B2B нет."
        if ent.canceled_at is not None:
            return False, f"Автопродление уже отменено. Доступ сохраняется до {_fmt_date(ent.valid_until)}."
        if ent.auto_renew_charge_id:
            await self.bot.call(
                "editUserStarSubscription",
                retries=0,
                user_id=int(tg_id),
                telegram_payment_charge_id=ent.auto_renew_charge_id,
                is_canceled=True,
            )
        updated = self.store.mark_b2b_canceled(tg_id)
        until = _fmt_date(updated.valid_until if updated else ent.valid_until)
        return True, f"Автопродление отменено. Все возможности сохранятся до <b>{until}</b>."

    async def handle_command(self, chat_id: int, user: dict[str, Any], cmd: str, text: str) -> None:
        uid = int(user.get("id") or chat_id)
        if cmd in ("/subscriptions", "/plans"):
            await self._show_subscriptions_menu(chat_id, uid)
            return
        if cmd == "/paysupport":
            contact = getattr(self.bot.s, "billing_support_contact", "") or ""
            await self.bot.send(chat_id, paysupport_text(uid, contact, include_b2b=self.store.b2b_enabled()))
            return
        if cmd == "/terms":
            await self.bot.send(chat_id, terms_text(include_b2b=self.store.b2b_enabled()))
            return
        if cmd == "/b2b":
            await self._show_b2b(chat_id, uid)
            return
        if cmd == "/grant":
            if uid not in self.bot.s.tg_allowed_ids:
                return
            parts = text.split()
            if len(parts) < 2:
                await self.show_admin_grant_menu(chat_id, uid)
                return
            target_raw = parts[1]
            sku = "plus_30d"
            days: int | None = None
            sub_id: int | None = None
            if len(parts) == 3:
                arg = parts[2].strip().lower()
                if arg in FOREVER_TOKENS:
                    days = FOREVER_DAYS
                elif parts[2].isdecimal():
                    days = int(parts[2])
                else:
                    sku = parts[2]
            elif len(parts) >= 4:
                sku = parts[2]
                arg = parts[3].strip().lower()
                if arg in FOREVER_TOKENS:
                    days = FOREVER_DAYS
                elif parts[3].isdecimal():
                    days = int(parts[3])
                else:
                    await self.bot.send(chat_id, "⚠️ Укажите число дней (например 7, 30, 90) или forever / навсегда.")
                    return
                if len(parts) >= 5 and parts[4].isdecimal():
                    sub_id = int(parts[4])
            msg_text = await self._execute_admin_grant(uid, target_raw, sku=sku, days=days, sub_id=sub_id)
            await self.bot.send(chat_id, msg_text)
            return
        if cmd == "/revoke":
            if uid not in self.bot.s.tg_allowed_ids:
                return
            parts = text.split()
            if len(parts) < 2:
                await self.bot.send(chat_id, "Формат: <code>/revoke &lt;tg_id | @username&gt;</code>")
                return
            msg_text = await self._execute_admin_revoke(uid, parts[1])
            await self.bot.send(chat_id, msg_text)
            return

    def _resolve_target(self, target_raw: str) -> tuple[int | None, str | None, Any | None]:
        """Разбирает tg_id или @username → (tg_id, clean_username, User|None)."""
        raw = target_raw.strip()
        if raw.isdecimal() and len(raw) <= 18:
            tid = int(raw)
            rec = self.bot.users.get(tid) if getattr(self.bot, "users", None) is not None else None
            return tid, (rec.username if rec else None), rec
        uname = normalize_username(raw)
        if not uname:
            raise ValueError("Укажите числовой Telegram ID или корректный @username (например, @ivan или 123456789).")
        rec = self.bot.users.find_by_username(uname) if getattr(self.bot, "users", None) is not None else None
        if rec is not None:
            return rec.tg_id, rec.username or uname, rec
        return None, uname, None

    async def _execute_admin_grant(
        self,
        admin_uid: int,
        target_raw: str,
        *,
        sku: str = "plus_30d",
        days: int | None = None,
        sub_id: int | None = None,
    ) -> str:
        try:
            if sku.startswith("b2b_"):
                return "Тариф больше недоступен."
            tid, uname, rec = self._resolve_target(target_raw)
            if tid is None:
                assert uname is not None
                pending = self.store.save_pending_grant(admin_uid, uname, sku=sku, days=days)
                plan_key = SKU_CATALOG.get(pending["sku"]).plan if pending["sku"] in SKU_CATALOG else "plus"
                return (
                    f"⏳ Пользователь <code>@{escape(uname)}</code> ещё не запускал бота.\n"
                    f"Сохранил отложенную выдачу <b>{escape(PLAN_TITLES.get(plan_key, plan_key))}</b> "
                    f"на <b>{_fmt_grant_days(int(pending['days']))}</b> — активируется автоматически, как только он напишет /start."
                )
            ent = self.store.grant_manual(admin_uid, tid, sku, target_sub_id=sub_id, days=days)
            who = f"@{escape(uname)} (<code>{tid}</code>)" if uname else f"<code>{tid}</code>"
            if rec and rec.first_name:
                who = f"{escape(rec.first_name)} · {who}"
            notified = ""
            if tid != admin_uid:
                try:
                    await self.bot.send(tid, _plus_activated_text(ent, granted=True))
                    notified = "\nУведомление пользователю отправлено."
                except Exception:
                    notified = "\n<i>Уведомление не доставлено (пользователь ещё не открыл чат с ботом).</i>"
            return (
                f"✅ Выдан <b>{escape(PLAN_TITLES.get(ent.plan, ent.plan))}</b>\n"
                f"Кому: {who}\n"
                f"Действует до: <b>{_fmt_date(ent.valid_until)}</b>{notified}"
            )
        except Exception as exc:
            return f"⚠️ {escape(str(exc))}"

    async def _execute_admin_revoke(self, admin_uid: int, target_raw: str) -> str:
        try:
            tid, uname, _ = self._resolve_target(target_raw)
            revoked_ent = self.store.revoke_manual(admin_uid, tid) if tid is not None else False
            revoked_pending = self.store.delete_pending_grant(uname, admin_uid) if uname else False
            if not revoked_ent and not revoked_pending:
                who = f"@{escape(uname)}" if uname else f"<code>{escape(target_raw)}</code>"
                return f"У {who} нет активного тарифа или отложенной выдачи."
            who = f"@{escape(uname)} (<code>{tid}</code>)" if (uname and tid) else (
                f"@{escape(uname)}" if uname else f"<code>{tid}</code>"
            )
            return f"🗑 Тариф снят для {who}."
        except Exception as exc:
            return f"⚠️ {escape(str(exc))}"

    async def show_admin_grant_menu(self, chat_id: int, admin_uid: int, *, edit_mid: int | None = None) -> None:
        self._awaiting_grant.add(admin_uid)
        admins = getattr(self.bot.s, "tg_allowed_ids", set()) or set()
        recent = self.bot.users.recent(12) if getattr(self.bot, "users", None) is not None else []
        candidates = [u for u in recent if u.tg_id not in admins][:6]
        pending = self.store.list_pending_grants(5)

        lines = [
            "🎁 <b>Выдача Aviaticket Plus</b>",
            "",
            "Выберите пользователя из списка или отправьте новым сообщением его <b>ID</b> или <b>@username</b>.",
            "<i>Быстрые команды:</i>",
            "• <code>/grant @username 30</code> — Plus на 30 дн.",
            "• <code>/grant @username forever</code> — Plus навсегда (∞)",
            "• <code>/grant 123456789 7</code> — Plus на 7 дн.",
            "• <code>/revoke @username</code> — снять тариф",
        ]
        if pending:
            lines.append("")
            lines.append("<b>⏳ Ожидают старта бота:</b>")
            for p in pending:
                lines.append(f"• <code>@{escape(p['username_lower'])}</code> — {_fmt_grant_days(int(p['days']))}")

        rows: list[list[dict[str, str]]] = []
        for u in candidates:
            plus = self.store.active_plus_for_user(u.tg_id)
            mark = "✨ " if plus is not None else ""
            uname = f"@{u.username}" if u.username else (u.first_name or "без имени")
            label = f"{mark}{uname} · {u.tg_id}"
            rows.append([_btn(label[:48], f"adm:grant_u:{u.tg_id}")])
        rows.append([_btn("◀ К звёздам", "adm:grant_cancel"), _btn("👥 Пользователи", "adm:users")])
        await self._reply(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)

    async def show_admin_grant_target(
        self, chat_id: int, admin_uid: int, target_raw: str, *, edit_mid: int | None = None
    ) -> None:
        try:
            tid, uname, rec = self._resolve_target(target_raw)
        except ValueError as exc:
            await self.bot.send(
                chat_id,
                f"⚠️ {escape(str(exc))}",
                reply_markup={"inline_keyboard": [[_btn("◀ Назад", "adm:grant")]]},
            )
            return

        key = str(tid) if tid is not None else f"@{uname}"
        lines = ["🎁 <b>Выдать Aviaticket Plus</b>", ""]
        has_active = False
        if tid is not None:
            who = f"@{escape(uname)} (<code>{tid}</code>)" if uname else f"<code>{tid}</code>"
            if rec and rec.first_name:
                who = f"{escape(rec.first_name)} · {who}"
            lines.append(f"Пользователь: {who}")
            ent = self.store.active_plus_for_user(tid) or self.store.active_b2b_for_user(tid)
            if ent is not None:
                has_active = True
                lines.append(f"Сейчас: <b>{escape(PLAN_TITLES.get(ent.plan, ent.plan))}</b> до <b>{_fmt_date(ent.valid_until)}</b>")
                if is_forever_ts(ent.valid_until):
                    lines.append("<i>Тариф действует бессрочно (∞).</i>")
                else:
                    lines.append("<i>Новая выдача Plus продлит текущий срок.</i>")
            else:
                lines.append("Сейчас: <b>Бесплатный</b>")
        else:
            assert uname is not None
            lines.append(f"Пользователь: <code>@{escape(uname)}</code>")
            lines.append("<i>Ещё не запускал бота — доступ активируется автоматически после /start.</i>")
            pend = self.store.get_pending_grant(uname)
            if pend is not None:
                has_active = True
                lines.append(f"Уже есть отложенная выдача: <b>{_fmt_grant_days(int(pend['days']))}</b>")

        lines.extend(["", "Выберите срок:"])
        rows: list[list[dict[str, str]]] = [
            [_btn("7 дней", f"adm:grant_do:7:{key}"), _btn("30 дней", f"adm:grant_do:30:{key}", "success")],
            [_btn("90 дней", f"adm:grant_do:90:{key}"), _btn("∞ Навсегда", f"adm:grant_do:0:{key}", "primary")],
        ]
        if has_active:
            rows.append([_btn("🗑 Снять тариф", f"adm:revoke_do:{key}", "danger")])
        rows.append([_btn("◀ К выбору", "adm:grant")])
        await self._reply(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)

    async def handle_admin_grant_callback(self, cq: dict[str, Any], data: str) -> None:
        cq_id = cq.get("id")
        uid = int((cq.get("from") or {}).get("id") or 0)
        msg = cq.get("message") or {}
        chat_id = int((msg.get("chat") or {}).get("id") or uid)
        edit_mid = msg.get("message_id") if not msg.get("photo") else None

        async def _ack(text: str = "") -> None:
            if cq_id:
                try:
                    await self.bot.call("answerCallbackQuery", callback_query_id=cq_id, text=text[:195] if text else None)
                except Exception:
                    pass

        parts = data.split(":")
        section = parts[1] if len(parts) > 1 else ""
        if section == "grant":
            await _ack()
            await self.show_admin_grant_menu(chat_id, uid, edit_mid=edit_mid)
            return
        if section == "grant_cancel":
            self._awaiting_grant.discard(uid)
            await _ack()
            await self.bot._show_admin_panel(chat_id, section="stars", message_id=edit_mid)
            return
        if section == "grant_u" and len(parts) >= 3:
            self._awaiting_grant.discard(uid)
            await _ack()
            await self.show_admin_grant_target(chat_id, uid, parts[2], edit_mid=edit_mid)
            return
        if section == "grant_do" and len(parts) >= 4:
            self._awaiting_grant.discard(uid)
            days = int(parts[2])
            target_key = ":".join(parts[3:])
            result_text = await self._execute_admin_grant(uid, target_key, sku="plus_30d", days=days)
            await _ack("Готово")
            await self._reply(
                chat_id,
                result_text,
                reply_markup={"inline_keyboard": [[_btn("🎁 Выдать ещё", "adm:grant"), _btn("◀ К звёздам", "adm:stars")]]},
                edit_mid=edit_mid,
            )
            return
        if section == "revoke_do" and len(parts) >= 3:
            self._awaiting_grant.discard(uid)
            target_key = ":".join(parts[2:])
            result_text = await self._execute_admin_revoke(uid, target_key)
            await _ack("Готово")
            await self._reply(
                chat_id,
                result_text,
                reply_markup={"inline_keyboard": [[_btn("🎁 К выдаче", "adm:grant"), _btn("◀ К звёздам", "adm:stars")]]},
                edit_mid=edit_mid,
            )
            return
        await _ack()

    async def _reply(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        edit_mid: int | None = None,
    ) -> None:
        """Плавное обновление экрана внутри меню подписок (текст → правка, фото → новое сообщение)."""
        if edit_mid is not None:
            try:
                await self.bot.call(
                    "editMessageText",
                    chat_id=chat_id,
                    message_id=edit_mid,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return
            except RuntimeError as exc:
                if "not modified" in str(exc).lower():
                    return
            except Exception:
                pass
        await self.bot.send(chat_id, text, reply_markup=reply_markup)

    def _sub_route_label(self, sub: Any) -> str:
        from .formatting import date_ru
        from .parsing import city_name

        arrow = "⇄" if sub.return_date else "→"
        when = date_ru(sub.depart)
        if sub.return_date:
            when += f"–{date_ru(sub.return_date)}"
        pax = f" ×{sub.adults}" if getattr(sub, "adults", 1) > 1 else ""
        return f"{city_name(sub.origin)} {arrow} {city_name(sub.destination)} · {when}{pax}"

    def _recent_route_label(self, entry: Any) -> str:
        from .formatting import date_ru
        from .parsing import city_name

        q = entry.query
        arrow = "⇄" if q.return_date else "→"
        when = date_ru(q.depart)
        if q.return_date:
            when += f"–{date_ru(q.return_date)}"
        pax = f" ×{q.adults}" if q.adults > 1 else ""
        return f"{city_name(q.origin)} {arrow} {city_name(q.destination)} · {when}{pax}"

    async def _send_invoice_card(
        self,
        chat_id: int,
        order: Order,
        *,
        subtitle: str = "",
        edit_mid: int | None = None,
        photo: bool = False,
    ) -> None:
        link = await self.create_invoice(order.id)
        spec = SKU_CATALOG[order.sku]
        head = f"<b>{escape(spec.title)} — {order.stars_amount} ⭐</b>"
        if subtitle:
            head += f"\n{escape(subtitle)}"
        body = f"{head}\n\n{escape(spec.description)}"
        if order.sku in ("trip_group", "trip_upgrade") and chat_id < 0:
            body += "\n\nСчёт откроется поверх чата. Оплатить может любой участник."
        rows: list[list[dict[str, str]]] = [
            [{"text": f"💳 Оплатить {order.stars_amount} ⭐", "url": link, "style": "success"}],
        ]
        if chat_id > 0 and spec.plan == "plus" and photo:
            from .clouds.plus import card

            rows[0][0]["text"] = f"Оплатить {order.stars_amount} ⭐"
            rows.append([_btn("Условия", "pay:terms"), _btn("‹ Назад", "pay:menu")])
            images = self.bot.s.cloud_cards and (await self.bot.cloud.prefs(chat_id)).images
            page = card("header", body, rows, images=images)
            await self.bot.cloud.delivery.publish(chat_id, page, edit_mid, photo=True)
            return
        if chat_id > 0:
            rows.append([_btn("ℹ️ Условия", "pay:terms"), _btn("‹ К подпискам", "pay:menu")])
        else:
            rows.append([_btn("Условия и возвраты", "pay:terms")])
        await self._reply(chat_id, body, reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)

    async def _show_subscriptions_menu(
        self, chat_id: int, uid: int, *, edit_mid: int | None = None,
        photo: bool = False, screen: str = "pay:menu",
    ) -> None:
        from .clouds import plus

        private = chat_id > 0
        images = self.bot.s.cloud_cards and (not private or (await self.bot.cloud.prefs(chat_id)).images)
        free = tier_for_plan("free", settings=self.bot.s)
        if screen.startswith("pay:feature:"):
            page = plus.feature(screen.split(":", 2)[2], free, images=images)
        else:
            # В общем чате не выдаём личные даты подписки и права администратора.
            now = time.time()
            b2b = self.store.active_b2b_for_user(uid, now) if private else None
            active = self.store.active_plus_for_user(uid, now) if private else None
            admin = private and uid in (self.bot.s.tg_allowed_ids or set())
            status = ""
            if b2b:
                name = escape(PLAN_TITLES.get(b2b.plan, b2b.plan))
                ending = " · продление отменено" if b2b.canceled_at else ""
                status = f"<b>{name}</b> до {_fmt_date(b2b.valid_until)}{ending}"
            elif active:
                status = f"<b>Plus активен до {_fmt_date(active.valid_until)}</b>"
            if admin:
                status = (status + "\n" if status else "") + "<i>Админ-доступ (до ∞) · все ограничения сняты</i>"

            if screen == "pay:compare":
                if private and not status:
                    status = "Сейчас у вас <b>бесплатный тариф</b>."
                page = plus.comparison(free, status, images=images)
            else:
                business = ""
                page = plus.overview(
                    status=status, renew=bool(active), business=business,
                    prices={d: SKU_CATALOG[f"plus_{d}d"].stars for d in (7, 30, 90)},
                    images=images,
                    forever=bool(active and is_forever_ts(active.valid_until)),
                )
        await self.bot.cloud.delivery.publish(chat_id, page, edit_mid, photo)

    async def _show_pick_solo(self, chat_id: int, uid: int, *, edit_mid: int | None = None) -> None:
        subs = getattr(self.bot, "subs", None)
        today = self.bot.dialog.today() if getattr(self.bot, "dialog", None) is not None else date.today()
        unpaid_subs = []
        active_keys: set[tuple] = set()
        if subs is not None:
            for sub in subs.list_active(uid):
                active_keys.add((sub.origin, sub.destination, sub.depart, sub.return_date, sub.adults))
                if self.store.active_entitlement_for_sub(sub.id) is None:
                    unpaid_subs.append(sub)
        recent_choices = []
        if subs is not None:
            for entry in subs.recent_searches(uid):
                q = entry.query
                if q.depart < today:
                    continue
                key = (q.origin, q.destination, q.depart, q.return_date, q.adults)
                if key in active_keys:
                    continue
                active_keys.add(key)
                recent_choices.append(entry)
                if len(recent_choices) >= 5:
                    break

        if len(unpaid_subs) == 1 and not recent_choices:
            sub = unpaid_subs[0]
            order = self.store.create_order(uid, "trip_solo", target_sub_id=sub.id, capacity_full=self._capacity_full())
            await self._send_invoice_card(chat_id, order, subtitle=self._sub_route_label(sub), edit_mid=edit_mid)
            return

        if not unpaid_subs and not recent_choices:
            text = (
                "<b>Trip Pass · Личный — 100 ⭐</b>\n\n"
                "Trip Pass подключается к конкретной поездке и действует до вылета (до 90 дн.).\n\n"
                "Сначала найдите нужный маршрут — после этого поездка появится здесь для оплаты в один клик."
            )
            rows = [
                [_btn("🔎 Найти билеты", "menu:go", "success")],
                [_btn("‹ К подпискам", "pay:menu")],
            ]
            await self._reply(chat_id, text, reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)
            return

        lines = [
            "<b>Trip Pass · Личный — 100 ⭐</b>",
            "",
            "Выберите поездку — счёт Telegram Stars откроется сразу после нажатия:",
        ]
        rows: list[list[dict[str, str]]] = []
        for sub in unpaid_subs[:5]:
            rows.append([_btn("🔔 " + self._sub_route_label(sub), f"pay:sub:{sub.id}", "primary")])
        for entry in recent_choices[: max(0, 6 - len(rows))]:
            rows.append([_btn("🕒 " + self._recent_route_label(entry), f"pay:draft:{entry.id}", "primary")])
        rows.append([_btn("🔎 Другой маршрут", "menu:go"), _btn("‹ К подпискам", "pay:menu")])
        await self._reply(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)

    async def _show_pick_group(self, chat_id: int, uid: int, *, edit_mid: int | None = None) -> None:
        cloud = getattr(self.bot, "cloud", None)
        groups = getattr(cloud, "groups", None) if cloud is not None else None
        gstore = getattr(groups, "store", None) if groups is not None else None
        trips = []
        if gstore is not None and hasattr(gstore, "list_by_owner"):
            for trip in gstore.list_by_owner(uid):
                ent = self.store.active_entitlement_for_sub(trip.sub.id)
                if ent is None or ent.plan != "trip_group":
                    trips.append((trip, ent))

        if len(trips) == 1:
            trip, ent = trips[0]
            sku = "trip_upgrade" if (ent is not None and ent.plan == "trip_solo") else "trip_group"
            order = self.store.create_order(
                uid, sku, target_sub_id=trip.sub.id, target_chat_id=trip.sub.chat_id,
                capacity_full=self._capacity_full(),
            )
            await self._send_invoice_card(chat_id, order, subtitle=self._sub_route_label(trip.sub), edit_mid=edit_mid)
            return

        if trips:
            lines = [
                "<b>Trip Pass · Беседа — 250 ⭐</b>",
                "",
                "Выберите совместную поездку для включения Про-режима:",
            ]
            rows = [
                [_btn("👥 " + self._sub_route_label(trip.sub), f"pay:grp:{trip.sub.id}", "primary")]
                for trip, _ in trips[:5]
            ]
            rows.append([_btn("‹ К подпискам", "pay:menu")])
            await self._reply(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)
            return

        text = (
            "<b>Trip Pass · Беседа — 250 ⭐</b>\n\n"
            "Про-режим подключается к совместной поездке в группе и действует для всех участников до вылета (до 90 дн.).\n\n"
            "<b>Как подключить:</b>\n"
            "1. Найдите билет и нажмите «Отслеживать в беседе».\n"
            "2. На карточке в беседе нажмите «✨ Про-режим · 250 ⭐» — или вернитесь сюда."
        )
        rows = [
            [_btn("🔎 Найти билеты", "menu:go", "success")],
            [_btn("‹ К подпискам", "pay:menu")],
        ]
        await self._reply(chat_id, text, reply_markup={"inline_keyboard": rows}, edit_mid=edit_mid)

    async def _show_pick_ext(self, chat_id: int, uid: int, *, edit_mid: int | None = None) -> None:
        subs = getattr(self.bot, "subs", None)
        today = self.bot.dialog.today() if getattr(self.bot, "dialog", None) is not None else date.today()
        rows: list[list[dict[str, str]]] = []
        for ent in self.store.active_sub_entitlements_for_payer(uid):
            sub = subs.get(ent.scope_id) if subs is not None else None
            if sub is None or not sub.active or sub.depart <= today:
                continue
            if depart_end_ts(sub.depart) - ent.valid_until <= DAY_SECONDS:
                continue
            price = 100 if ent.plan == "trip_group" else 50
            rows.append([_btn(f"{self._sub_route_label(sub)} · {price} ⭐", f"pay:ext:{sub.id}", "primary")])
        if not rows:
            await self._reply(
                chat_id,
                "Сейчас нет Trip Pass, которым требуется продление.",
                reply_markup={"inline_keyboard": [[_btn("‹ К подпискам", "pay:menu")]]},
                edit_mid=edit_mid,
            )
            return
        rows.append([_btn("‹ К подпискам", "pay:menu")])
        await self._reply(
            chat_id,
            "<b>Продление Trip Pass (+30 дн.)</b>\n\nВыберите поездку:",
            reply_markup={"inline_keyboard": rows},
            edit_mid=edit_mid,
        )

    async def _show_b2b(self, chat_id: int, uid: int) -> None:
        ent = self.store.active_b2b_for_user(uid)
        if ent is not None:
            chats = self.store.list_b2b_chats(uid)
            active_trips, uniq = self._b2b_counts(uid, chats)
            rows = [
                [_btn("📋 Сводка", "b2b:summary"), _btn("✏️ Подпись", "b2b:brand")],
                [_btn("📥 Экспорт CSV", "b2b:csv"), _btn("⚙️ Беседы", "b2b:chats")],
            ]
            if ent.canceled_at is None:
                rows.append([_btn("Отменить автопродление", "b2b:cancel_ask", "danger")])
            rows.append([_btn("‹ К подпискам", "pay:menu")])
            await self.bot.send(
                chat_id,
                b2b_cabinet_text(ent, chats_used=len(chats), active_trips=active_trips, unique_routes=uniq),
                reply_markup={"inline_keyboard": rows},
            )
            return

        await self._show_subscriptions_menu(chat_id, uid)

    def _b2b_counts(self, uid: int, chats: list[Entitlement]) -> tuple[int, int]:
        subs = getattr(self.bot, "subs", None)
        if subs is None:
            return 0, 0
        chat_ids = {c.scope_id for c in chats} | {uid}
        active = [s for s in subs.list_all_active() if s.chat_id in chat_ids]
        uniq = {s.group_key() for s in active}
        return len(active), len(uniq)

    async def handle_callback(self, cq: dict[str, Any]) -> None:
        cq_id = cq.get("id")
        data = cq.get("data") or ""
        user = cq.get("from") or {}
        uid = int(user.get("id") or 0)
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = int(chat.get("id") or uid)

        async def _ack(text: str = "", *, alert: bool = False) -> None:
            if cq_id:
                try:
                    await self.bot.call(
                        "answerCallbackQuery",
                        callback_query_id=cq_id,
                        text=text[:195] if text else None,
                        show_alert=alert or None,
                    )
                except Exception:
                    pass

        try:
            edit_mid = msg.get("message_id") if (chat_id > 0 and not msg.get("photo")) else None
            if data in ("pay:menu", "pay:plus:grp", "pay:compare") or data.startswith("pay:feature:"):
                from .clouds.plus import TOPICS

                if data.startswith("pay:feature:") and data.split(":", 2)[2] not in TOPICS:
                    await _ack("Эта кнопка устарела.", alert=True)
                    return
                await _ack()
                # Не заменяем общую карточку поездки или сообщение другого участника.
                menu_mid = msg.get("message_id") if chat_id > 0 and data != "pay:plus:grp" else None
                await self._show_subscriptions_menu(
                    chat_id, uid, edit_mid=menu_mid, photo=bool(msg.get("photo")), screen=data,
                )
                return
            if data == "pay:support":
                await _ack()
                contact = getattr(self.bot.s, "billing_support_contact", "") or ""
                rows = [[_btn("ℹ️ Условия", "pay:terms"), _btn("‹ К подпискам", "pay:menu")]] if chat_id > 0 else None
                await self._reply(
                    chat_id,
                    paysupport_text(uid, contact, include_b2b=self.store.b2b_enabled()),
                    reply_markup={"inline_keyboard": rows} if rows else None,
                    edit_mid=edit_mid,
                )
                return
            if data == "pay:pick:solo":
                await _ack()
                await self._show_pick_solo(chat_id, uid, edit_mid=edit_mid)
                return
            if data == "pay:pick:group":
                await _ack()
                await self._show_pick_group(chat_id, uid, edit_mid=edit_mid)
                return
            if data == "pay:pick:ext":
                await _ack()
                await self._show_pick_ext(chat_id, uid, edit_mid=edit_mid)
                return
            if data.startswith("pay:draft:"):
                raw_id = data.split(":", 2)[2]
                subs = getattr(self.bot, "subs", None)
                today = self.bot.dialog.today() if getattr(self.bot, "dialog", None) is not None else date.today()
                entry = (
                    next((e for e in subs.recent_searches(uid) if str(e.id) == raw_id), None)
                    if subs is not None
                    else None
                )
                if entry is None or entry.query.depart < today:
                    await _ack("Эта поездка устарела. Выполните новый поиск.", alert=True)
                    return
                from .subscriptions import criteria_to_json

                q = entry.query
                draft_json = json.dumps(
                    {
                        "origin": q.origin,
                        "destination": q.destination,
                        "depart": q.depart.isoformat(),
                        "return_date": q.return_date.isoformat() if q.return_date else None,
                        "adults": q.adults,
                        "currency": q.currency,
                        "baggage_mode": entry.baggage_mode,
                        "criteria": criteria_to_json(entry.criteria),
                        "flight_filter": "",
                    },
                    ensure_ascii=False,
                )
                order = self.store.create_order(
                    uid, "trip_solo", draft_json=draft_json, capacity_full=self._capacity_full()
                )
                await _ack()
                await self._send_invoice_card(
                    chat_id, order, subtitle=self._recent_route_label(entry), edit_mid=edit_mid
                )
                return
            if data == "pay:terms":
                await _ack()
                rows = [[_btn("✉️ Поддержка", "pay:support"), _btn("‹ К подпискам", "pay:menu")]] if chat_id > 0 else None
                await self._reply(
                    chat_id,
                    terms_text(include_b2b=self.store.b2b_enabled()),
                    reply_markup={"inline_keyboard": rows} if rows else None,
                    edit_mid=edit_mid,
                )
                return
            if data in ("pay:b2b:info", "b2b:info", "b2b:home"):
                await _ack()
                await self._show_b2b(chat_id, uid)
                return
            if data.startswith(("b2b:waitlist:", "pay:buy:b2b_")):
                await _ack("Тариф больше недоступен.", alert=True)
                return
            if data == "b2b:cancel_ask":
                ent = self.store.active_b2b_for_user(uid)
                if ent is None:
                    await _ack("Активной подписки нет.", alert=True)
                    return
                await _ack()
                await self.bot.send(
                    chat_id,
                    f"Отменить автопродление <b>{escape(PLAN_TITLES[ent.plan])}</b>?\n\n"
                    f"Следующего списания не будет. Доступ сохранится до <b>{_fmt_date(ent.valid_until)}</b>.",
                    reply_markup={
                        "inline_keyboard": [
                            [_btn("Да, отменить автопродление", "b2b:cancel_confirm", "danger")],
                            [_btn("Оставить подписку", "b2b:home")],
                        ]
                    },
                )
                return
            if data == "b2b:cancel_confirm":
                ok, text = await self.cancel_b2b_renewal(uid)
                await _ack("Готово" if ok else text, alert=not ok)
                if ok:
                    await self.bot.send(chat_id, text)
                return
            if data == "b2b:chats":
                chats = self.store.list_b2b_chats(uid)
                lines = ["<b>Подключённые беседы и каналы</b>", ""]
                if not chats:
                    lines.append("Пока нет подключённых бесед.")
                else:
                    lines.extend(f"• <code>{c.scope_id}</code> · до {_fmt_date(c.valid_until)}" for c in chats)
                await _ack()
                await self.bot.send(chat_id, "\n".join(lines))
                return
            if data == "b2b:brand":
                ent = self.store.active_b2b_for_user(uid)
                if ent is None:
                    await _ack("Нужна активная подписка B2B.", alert=True)
                    return
                self._awaiting_brand.add(uid)
                await _ack()
                await self.bot.send(
                    chat_id,
                    "Отправьте новым сообщением подпись бренда (до 36 символов, без ссылок).\n"
                    "Чтобы убрать подпись, отправьте <code>-</code>.",
                    reply_markup={"inline_keyboard": [[_btn("Отмена", "b2b:brand_cancel")]]},
                )
                return
            if data == "b2b:brand_cancel":
                self._awaiting_brand.discard(uid)
                await _ack("Отменено")
                await self._show_b2b(chat_id, uid)
                return
            if data == "b2b:csv":
                ent = self.store.active_b2b_for_user(uid)
                if ent is None:
                    await _ack("Нужна активная подписка B2B.", alert=True)
                    return
                cloud = getattr(self.bot, "cloud", None)
                groups = getattr(cloud, "groups", None) if cloud is not None else None
                gstore = getattr(groups, "store", None) if groups is not None else None
                csv_bytes, count = self.store.export_b2b_csv(uid, getattr(self.bot, "subs", None), gstore)
                await _ack(f"Готово ({count} строк)")
                await self.bot.call(
                    "sendDocument",
                    chat_id=chat_id,
                    files={"document": ("aviaticket_trips.csv", csv_bytes, "text/csv")},
                    caption=f"Экспорт поездок B2B · {count} зап.",
                )
                return
            if data == "b2b:summary":
                ent = self.store.active_b2b_for_user(uid)
                if ent is None:
                    await _ack("Нужна активная подписка B2B.", alert=True)
                    return
                chats = self.store.list_b2b_chats(uid)
                active_trips, uniq = self._b2b_counts(uid, chats)
                await _ack()
                await self.bot.send(
                    chat_id,
                    b2b_cabinet_text(ent, chats_used=len(chats), active_trips=active_trips, unique_routes=uniq),
                )
                return
            if data.startswith("pay:grp:"):
                sid = int(data.split(":", 2)[2])
                ent = self.store.active_entitlement_for_sub(sid)
                if ent is not None and ent.plan == "trip_group":
                    await _ack("Про-режим для этой поездки уже активен.", alert=True)
                    return
                sku = "trip_upgrade" if (ent is not None and ent.plan == "trip_solo") else "trip_group"
                sub = getattr(self.bot, "subs", None).get(sid) if getattr(self.bot, "subs", None) is not None else None
                target_chat = chat_id if chat_id < 0 else (sub.chat_id if (sub is not None and sub.chat_id < 0) else None)
                order = self.store.create_order(
                    uid, sku, target_sub_id=sid, target_chat_id=target_chat,
                    capacity_full=self._capacity_full(),
                )
                await _ack()
                await self._send_invoice_card(
                    chat_id,
                    order,
                    subtitle=self._sub_route_label(sub) if sub is not None else "",
                    edit_mid=edit_mid if chat_id > 0 else None,
                )
                return
            if data.startswith("pay:ord:"):
                oid = int(data.split(":", 2)[2])
                order = self.store.get_order(oid)
                if order is None or order.tg_id != uid or order.status != "pending":
                    await _ack("Счёт устарел. Откройте билет заново.", alert=True)
                    return
                await _ack()
                await self._send_invoice_card(chat_id, order, edit_mid=edit_mid)
                return
            if data.startswith("pay:buy:"):
                sku = data.split(":", 2)[2]
                order = self.store.create_order(uid, sku, capacity_full=self._capacity_full())
                await _ack()
                from_photo = chat_id > 0 and bool(msg.get("photo")) and SKU_CATALOG[sku].plan == "plus"
                await self._send_invoice_card(
                    chat_id, order, edit_mid=msg.get("message_id") if from_photo else edit_mid,
                    photo=from_photo,
                )
                return
            if data.startswith(("pay:sub:", "pay:up:", "pay:ext:")):
                _, kind, sid_raw = data.split(":", 2)
                sid = int(sid_raw)
                if kind == "sub":
                    sku = "trip_solo"
                elif kind == "up":
                    sku = "trip_upgrade"
                else:
                    ent = self.store.active_entitlement_for_sub(sid)
                    sku = "trip_group_ext30" if (ent and ent.plan == "trip_group") else "trip_solo_ext30"
                sub = getattr(self.bot, "subs", None).get(sid) if getattr(self.bot, "subs", None) is not None else None
                target_chat = chat_id if chat_id < 0 else (sub.chat_id if (sub is not None and sub.chat_id < 0) else None)
                order = self.store.create_order(
                    uid, sku, target_sub_id=sid, target_chat_id=target_chat,
                    capacity_full=self._capacity_full(),
                )
                await _ack()
                await self._send_invoice_card(
                    chat_id,
                    order,
                    subtitle=self._sub_route_label(sub) if sub is not None else "",
                    edit_mid=edit_mid,
                )
                return
            if data.startswith("pay:refund:"):
                oid = int(data.split(":", 2)[2])
                ok, text = await self.refund_order(oid, uid, force=False)
                await _ack("Возврат выполнен" if ok else text, alert=not ok)
                if ok:
                    await self.bot.send(chat_id, text)
                return
            if data.startswith("pay:refund_skip:"):
                await _ack("Хорошо, продолжаем проверять.")
                return
            await _ack("Эта кнопка устарела.", alert=True)
        except ValueError as exc:
            await _ack(str(exc), alert=True)
        except Exception:
            log.exception("ошибка обработки callback биллинга: %s", data)
            await _ack("Не удалось обработать оплату. Попробуйте позже.", alert=True)
