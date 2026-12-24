# Спецификация биллинга Aviaticket (Telegram Stars · `XTR`)

Точная SQLite-схема, контракт модуля `src/avia/billing.py` и карта интеграции в существующие файлы репозитория.
Фича проектируется под флаг **`BILLING_ENABLED=0`** по умолчанию: при выключенном флаге бот работает ровно как сейчас.

---

## 1. Конфигурация и флаги окружения ([src/avia/config.py](/home/t3code/projects/aviaticket-review/src/avia/config.py))

Добавить в `Settings` и `load_settings()`:

```python
billing_enabled: bool = False               # BILLING_ENABLED=1 включает лимиты и оплату Stars
billing_support_contact: str = ""           # BILLING_SUPPORT_CONTACT=@username для /paysupport
billing_free_subs: int = 1                  # личных бесплатных подписок (при BILLING_ENABLED=1)
billing_free_group_trips: int = 1           # бесплатных поездок на беседу
billing_free_daily_searches: int = 15       # поисков/сут на Free
billing_free_daily_deep: int = 1            # глубоких поисков/сут на Free
billing_b2b_start_cap: int = 10             # стоп-кран активных B2B Старт
billing_b2b_pro_cap: int = 4                # стоп-кран активных B2B Про (на 5 телефонах)
billing_capacity_stop_pct: float = 75.0     # % загрузки планировщика для автозакрытия B2B Про
billing_order_ttl_seconds: int = 1800       # TTL неоплаченного счёта (30 мин)
billing_trip_max_days: int = 90             # макс. срок Trip Pass до вылета
billing_star_usd: float = 0.013             # ставка выплаты Fragment для отчётов /admin
billing_refund_reserve_pct: float = 10.0    # буфер возвратов в /admin
```

> **Требование при включении `BILLING_ENABLED=1`:** рекомендуется **`DB_SINGLE=1`** ([statedb.py](/home/t3code/projects/aviaticket-review/src/avia/statedb.py)), чтобы перевод заказа в `paid`, выдача `entitlements` и создание/изменение `subscriptions`/`group_trips` проходили **в одной транзакции SQLite (`BEGIN IMMEDIATE`)**. При `DB_SINGLE=0` биллинг всё равно пишет в базу `users` (атомарность между `payment_orders` и `entitlements` сохраняется, а cross-DB запись в `subscriptions` делается с компенсацией/повтором по `pending_activation`).

---

## 2. Точная схема SQLite

### 2.1. Регистрация в [src/avia/statedb.py](/home/t3code/projects/aviaticket-review/src/avia/statedb.py)

Сейчас в `statedb.py`:
- `SCHEMA_VERSION = 2` (`_m1_import_legacy`, `_m2_chat_state`)
- `_schema_groups()` проверяет **каждую** таблицу в `avia.sqlite` по `SCHEMA` модулей `users`, `subscriptions`, `history`, `group_store`, `metrics` и множеству `KT4_TABLES`.

**Важно:** если добавить таблицы биллинга и не зарегистрировать их в `_schema_groups()`, откат `export_legacy()` (`db-rollback`) упадёт с `MigrationError: таблицы без старого файла`.

**Правка:**
1. В `statedb.py` добавить миграцию `(3, _m3_billing)` → `SCHEMA_VERSION = 3` (выполняет `billing.SCHEMA`).
2. В `_schema_groups()` добавить `("users", billing)` — тогда при `db-rollback` таблицы биллинга аккуратно выгружаются в `users.sqlite` и ничего не теряется.

### 2.2. DDL (`src/avia/billing.py` → `SCHEMA`)

```sql
CREATE TABLE IF NOT EXISTS payment_orders (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id                       INTEGER NOT NULL,
    sku                         TEXT NOT NULL,
    -- Привязка заказа: к поездке (sub_id), беседе (chat_id) или пользователю
    target_sub_id               INTEGER,
    target_chat_id              INTEGER,
    -- Черновик для сценария «оплата до создания подписки» (JSON, ≤ 4 КБ)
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
    -- user: B2B-подписка владельца или глубокие кредиты
    -- sub:  Trip Pass (личный или групповой), привязан к subscriptions.id
    -- chat: привязанная беседа/канал в рамках B2B
    scope                TEXT NOT NULL CHECK (scope IN ('user', 'sub', 'chat')),
    scope_id             INTEGER NOT NULL,
    plan                 TEXT NOT NULL CHECK (plan IN ('trip_solo', 'trip_group', 'b2b_start', 'b2b_pro')),
    payer_id             INTEGER NOT NULL,
    order_id             INTEGER REFERENCES payment_orders(id),
    -- Зафиксированный снимок поездки для Trip Pass (менять маршрут/даты/adults нельзя)
    locked_route_key     TEXT,
    valid_from           REAL NOT NULL,
    valid_until          REAL NOT NULL,
    active               INTEGER NOT NULL DEFAULT 1,
    -- Параметры квот / white-label
    trip_cap             INTEGER NOT NULL DEFAULT 1,
    unique_route_cap     INTEGER NOT NULL DEFAULT 1,
    chat_cap             INTEGER NOT NULL DEFAULT 0,
    deep_credits         INTEGER NOT NULL DEFAULT 0,
    branding_text        TEXT,
    branding_logo_path   TEXT,
    -- Нативная рекуррентная подписка Stars (только для b2b_*)
    auto_renew_charge_id TEXT,
    canceled_at          REAL,
    -- Учёт «гарантии первого дня» (24ч)
    first_ok_check_at    REAL,
    refund_offered_at    REAL,
    expiry_warned_at     REAL,
    created_at           REAL NOT NULL,
    updated_at           REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_entitlements_active_scope
    ON entitlements (scope, scope_id)
    WHERE active = 1 AND plan IN ('trip_solo', 'trip_group', 'b2b_start', 'b2b_pro');
CREATE INDEX IF NOT EXISTS ix_entitlements_payer ON entitlements (payer_id, active);
CREATE INDEX IF NOT EXISTS ix_entitlements_valid ON entitlements (active, valid_until);

-- Счётчик ежедневных глубоких поисков и суточных поисков по тарифам (не ломает users.search_count)
CREATE TABLE IF NOT EXISTS daily_quotas (
    tg_id       INTEGER NOT NULL,
    day         TEXT NOT NULL,
    deep_used   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tg_id, day)
);

-- Лист ожидания на B2B при стоп-кране
CREATE TABLE IF NOT EXISTS b2b_waitlist (
    tg_id       INTEGER PRIMARY KEY,
    plan        TEXT NOT NULL CHECK (plan IN ('b2b_start', 'b2b_pro')),
    username    TEXT,
    note        TEXT,
    created_at  REAL NOT NULL,
    notified_at REAL
);

-- Неизменяемый журнал всех денежных и тарифных событий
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
```

**Почему такая схема надёжна:**
- `ux_entitlements_active_scope` гарантирует на уровне БД, что на одну поездку (`scope='sub', scope_id=sub_id`) или одного B2B-владельца (`scope='user', scope_id=tg_id`) не появятся две конфликтующие активные записи.
- `telegram_payment_charge_id UNIQUE` гарантирует **строгую идемпотентность** при повторной доставке `successful_payment` от Telegram.
- `locked_route_key` (`"{origin}|{destination}|{depart}|{return_date}|{adults}|{currency}"`) запрещает подменить маршрут/даты на уже оплаченном Trip Pass (смена фильтров багажа/времени/пересадок при этом разрешена).
- **Миграция группа → супергруппа** (`group_store.py`): Trip Pass привязан к `scope='sub'`, поэтому переживает смену `chat_id` автоматически; для `scope='chat'` (B2B) в `migrate(old_id, new_id)` достаточно `UPDATE entitlements SET scope_id = ? WHERE scope = 'chat' AND scope_id = ?`.
- **Выход плательщика из беседы:** право висит на `scope='sub'`, `payer_id` остаётся только для истории и чеков — остальные участники продолжают пользоваться поездкой.
- **B2B-связка `scope='chat'`:** при привязке беседы к B2B-подписке создаётся строка `scope='chat', scope_id=chat_id, payer_id=owner_tg_id, valid_until=owner_b2b.valid_until` — все поездки в этой беседе автоматически наследуют `tier 0`, подпись бренда и лимиты владельца. *(При продлении B2B `valid_until` обновляется и на дочерних `scope='chat'` в одной транзакции.)*

> **Важное уточнение для `ux_entitlements_active_scope`:** если пользователь сначала купил **Trip Pass** (`scope='sub'`), а потом оформил **B2B** (`scope='user'`), индексы не конфликтуют, потому что `scope` разный. При расчёте прав берём **максимальный** активный уровень (`B2B > Trip Pass > Free`).

---

## 3. Контракт модуля `src/avia/billing.py`

### 3.1. Каталог SKU (`SKU_CATALOG`)

```python
@dataclass(frozen=True)
class SkuSpec:
    sku: str
    plan: str                          # 'trip_solo' | 'trip_group' | 'b2b_start' | 'b2b_pro'
    stars: int
    title: str                         # ≤ 32 символов
    label: str                         # prices[0].label
    description: str                   # ≤ 255 символов
    subscription_period: int | None    # 2592000 для B2B, None для разовых
    max_days: int                      # 90 для Trip Pass, 30 для продления/B2B
    deep_credits: int                  # 5 / 10 / 0 (для B2B суточный лимит)
    trip_cap: int                      # 1 / 1 / 10 / 25
    unique_route_cap: int              # 1 / 1 / 10 / 20
    chat_cap: int                      # 0 / 1 / 1 / 3
```

| SKU | `stars` | `subscription_period` | `max_days` | `deep_credits` | `trip_cap` | `unique_route_cap` | `chat_cap` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `trip_solo` | 100 | `None` | 90 | 5 | 1 | 1 | 0 |
| `trip_group` | 250 | `None` | 90 | 10 | 1 | 1 | 1 |
| `trip_upgrade` | 150 | `None` | 0 *(сохраняет срок)* | +5 | 1 | 1 | 1 |
| `trip_solo_ext30` | 50 | `None` | +30 | 0 | 1 | 1 | 0 |
| `trip_group_ext30` | 100 | `None` | +30 | 0 | 1 | 1 | 1 |
| `b2b_start` | 1000 | `2592000` | 30 | 0 *(10/сут)* | 10 | 10 | 1 |
| `b2b_pro` | 2500 | `2592000` | 30 | 0 *(25/сут)* | 25 | 20 | 3 |

### 3.2. Вычисляемые права (`EffectiveTier`)

```python
@dataclass(frozen=True)
class EffectiveTier:
    name: str                          # 'free' | 'trip_solo' | 'trip_group' | 'b2b_start' | 'b2b_pro'
    rank: int                          # 0=B2B, 1=Trip Pass, 2=Free (для планировщика)
    allow_flight_filter: bool
    allow_full_history: bool           # 30+ дн., лучший сайт, совет «брать/ждать»
    allow_price_changes_mode: bool     # режим «рост и снижение» + пороги 3/5/10%
    allow_buyer_reminders: bool        # напоминания «кто не купил»
    allow_anomaly_alerts: bool         # B2B: ≥15% от медианы
    daily_search_limit: int            # 15 / 30 / 30 / 40 / 80
    daily_deep_limit: int              # 1 / 1 (+deep_credits) / 10 / 25
    poll_intervals: tuple[int, int, int]  # (>30д, 8-30д, <=7д) в секундах
    branding_text: str | None
    payer_id: int | None
    valid_until: float | None
```

Значения `poll_intervals`:
- **Free:** `(7200, 5400, 2700)` — 120 / 90 / 45 мин
- **Trip Pass & B2B Старт:** `(3600, 2700, 1800)` — 60 / 45 / 30 мин
- **B2B Про:** `(2700, 1800, 1200)` — 45 / 30 / 20 мин

### 3.3. Методы `BillingStore` (чистый синхронный слой SQLite, как `UserStore` / `GroupStore`)

1. **`create_order(tg_id, sku, *, target_sub_id=None, target_chat_id=None, draft_json=None, now) -> Order`**
   - Проверяет лимиты/стоп-кран (`check_capacity_for_sku`) и отсутствие уже активного дублирующего Trip Pass.
   - Для `trip_upgrade` проверяет наличие активного `trip_solo` на тот же `target_sub_id` (и `payer_id` или доступ).
   - Пишет `payment_orders(status='pending', expires_at=now + ttl)` + `billing_audit('order_created')`.
2. **`validate_pre_checkout(payload: str, tg_id: int, currency: str, total_amount: int, now: float) -> tuple[bool, str]`**
   - Работает **строго по SQLite (< 50 мс)**, никаких сетевых вызовов (жёсткий таймаут Telegram = 10 с!).
   - Проверки по порядку: формат `ord:<id>` → заказ существует и не истёк → `status == 'pending'` → `currency == 'XTR'` и `total_amount == order.stars_amount` → поездка (если `target_sub_id`) всё ещё активна и дата вылета не прошла → на поездке ещё нет `trip_group` (защита от двойной оплаты в беседе!) → для `b2b_*` не превышен стоп-кран (для продления уже активной подписки стоп-кран не блокирует!).
   - Возвращает `(True, "")` или `(False, human_ru_reason)`.
3. **`apply_successful_payment(payload: str, tg_id: int, currency: str, total_amount: int, charge_id: str, provider_charge_id: str | None, now: float, *, on_paid=None) -> PaymentOutcome`**
   - `BEGIN IMMEDIATE`.
   - Идемпотентность: если `telegram_payment_charge_id == charge_id` уже в базе → вернуть `PaymentOutcome(already_processed=True, ...)`.
   - Если `order.status == 'paid'` с *другим* `charge_id` (крайний случай гонки двух оплат) → пометить `failure_reason='duplicate_order'` и вернуть флаг `needs_refund=True` для автоматического `refundStarPayment`!
   - Для `trip_solo`/`trip_group`: `valid_until = min(now + 90*86400, depart_end_ts)`.
   - Для `trip_upgrade`: обновляет существующий `entitlement` `trip_solo → trip_group`, `deep_credits += 5`, срок не сбрасывает.
   - Для `trip_*_ext30`: `valid_until = min(max(ent.valid_until, now) + 30*86400, depart_end_ts)`.
   - Для `b2b_*`: если активной подписки нет — создаёт; если это **автопродление** от Telegram (`is_recurring=True` или уже есть запись того же `plan`) — сдвигает `valid_until = max(ent.valid_until, now) + 30*86400` и продлевает дочерние `scope='chat'`.
   - Если передан `draft_json` (оплата новой поездки до её создания), вызывает callback `on_paid(db, order)` внутри **той же** транзакции (при `DB_SINGLE=1`).
   - Пишет `billing_audit('payment_applied')`.
4. **`mark_refunded(order_id, actor_id, reason, now)`** — ставит `status='refunded'`, `active=0` на выданном Trip Pass (если это был апгрейд — откатывает `trip_group → trip_solo`, либо деактивирует по политике), пишет `billing_audit('refunded')`.
5. **`effective_for_user(tg_id, now) -> EffectiveTier`** — учитывает `tg_allowed_ids` (админы получают максимум бесплатно), активный `b2b_*`, и число активных личных `trip_solo`.
6. **`effective_for_sub(sub_id, chat_id, owner_id=None, now=None) -> EffectiveTier`** — порядок приоритетов: `scope='chat'` (B2B) → `scope='sub'` (Trip Pass) → `scope='user'` (B2B владельца) → `Free`.
7. **`consume_deep_credit(tg_id, sub_id, day, now) -> bool`** — сначала списывает суточную квоту (`daily_deep_limit`), затем `entitlements.deep_credits` (привязанные к поездке).
8. **`record_check_result(sub_id, ok: bool, now: float) -> bool`** — если `ok=True` и `first_ok_check_at IS NULL`, заполняет `first_ok_check_at = now`. Если `ok=False` и с `valid_from` прошло ≥ 24 ч, а `first_ok_check_at IS NULL` и `refund_offered_at IS NULL` — ставит `refund_offered_at` и возвращает `True` (сигнал боту предложить возврат).
9. **`stats_summary(now) -> dict`** — выручка 24ч/7д/30д, разбивка по SKU, `avail_stars` (`paid_at <= now - 21*86400`), `hold_stars`, `reserve_stars`, прогресс до `$10` (серверы) и `$60` (+1 телефон), число B2B и лист ожидания.
10. **`migrate_chat(old_chat_id, new_chat_id)`** — переносит `scope='chat'` и `payment_orders.target_chat_id` при апгрейде группы в супергруппу.
11. **`set_branding(tg_id, text: str | None) -> str`** — санитизация (≤ 36 симв., запрет переводов строк, управляющих символов и произвольных HTML/URL-схем).
12. **`check_unique_route_cap(b2b_ent, new_route_key) -> bool`** — считает уникальные `group_key` по всем активным подпискам `scope='chat'` владельца B2B.

### 3.4. Сервис `BillingService` (тонкая async-обёртка над Bot API)

- `create_invoice(order_id) -> str` — вызывает `bot.call("createInvoiceLink", title=..., description=..., payload=f"ord:{order.id}", provider_token="", currency="XTR", prices=[{"label": ..., "amount": ...}], subscription_period=...)`, кеширует `invoice_link` в заказе.
- `handle_pre_checkout(pcq: dict)` — **обязательно** отвечает `answerPreCheckoutQuery` (`retries=0`).
- `handle_successful_payment(msg: dict)` — обрабатывает `msg["successful_payment"]`, уведомляет плательщика (и беседу, если `trip_group`/`trip_upgrade`), при `needs_refund=True` сразу делает `refundStarPayment`.
- `refund_order(order_id, actor_id, *, force=False) -> tuple[bool, str]` — вызывает `refundStarPayment(user_id=order.tg_id, telegram_payment_charge_id=order.telegram_payment_charge_id)` (`retries=0`!), **только** после проверки `force=True` (админ) либо `now - ent.valid_from >= 86400 and ent.first_ok_check_at is None`.
- `cancel_b2b_renewal(tg_id)` — вызывает `editUserStarSubscription(user_id=tg_id, telegram_payment_charge_id=ent.auto_renew_charge_id, is_canceled=True)` (`retries=0`!), затем помечает `canceled_at = now`.

---

## 4. Диаграмма платёжного потока (Telegram Stars)

```mermaid
sequenceDiagram
    participant U as Пользователь / Участник беседы
    participant B as Bot + BillingService
    participant DB as avia.sqlite (WAL)
    participant TG as Telegram Bot API

    U->>B: Нажал «Trip Pass · 250 ⭐»
    B->>DB: create_order (status=pending, BEGIN IMMEDIATE)
    B->>TG: createInvoiceLink(XTR, payload="ord:42")
    TG-->>B: https://t.me/$...
    B-->>U: Кнопка url «Оплатить 250 ⭐» (поверх чата)
    U->>TG: Подтверждает оплату
    TG->>B: pre_checkout_query (таймаут 10 с)
    B->>DB: validate_pre_checkout (<50 мс, без сети)
    alt Заказ валиден и поездка не оплачена
        B->>TG: answerPreCheckoutQuery(ok=true)
        TG-->>U: Списание 250 ⭐
        TG->>B: message.successful_payment (charge_id)
        B->>DB: BEGIN IMMEDIATE: paid + UNIQUE(charge_id) + entitlements
        B-->>U: Квитанция + ID оплаты (/paysupport)
        B-->>U: В беседу: «✨ Про-режим включил @user»
    else Уже оплачено / просрочено / стоп-кран
        B->>TG: answerPreCheckoutQuery(ok=false, error_message)
        TG-->>U: Отмена без списания ⭐
    end
```

---

## 5. Точная карта интеграции в существующие файлы

> **Важно:** не вносить правки в `group_*.py` параллельно с текущей незакоммиченной работой в ветке `t3/group-trips`. Внедрять отдельным коммитом/веткой после фиксации `t3/group-trips`.

| Файл | Точка интеграции (проверено по коду) | Что меняем |
|---|---|---|
| [src/avia/config.py](/home/t3code/projects/aviaticket-review/src/avia/config.py) | `Settings`, `load_settings()` | Добавить флаги `BILLING_*` (по умолчанию `BILLING_ENABLED=0`) |
| [src/avia/statedb.py](/home/t3code/projects/aviaticket-review/src/avia/statedb.py) | `MIGRATIONS`, `SCHEMA_VERSION`, `_schema_groups()` | Миграция `(3, _m3_billing)` → `SCHEMA_VERSION = 3`; добавить `("users", billing)` в `_schema_groups()` |
| [src/avia/bot.py](/home/t3code/projects/aviaticket-review/src/avia/bot.py) | `TG_NO_RETRY_METHODS` (стр. 86) | Добавить `"answerPreCheckoutQuery"`, `"refundStarPayment"`, `"editUserStarSubscription"` (не повторять денежные запросы вслепую!) |
| [src/avia/bot.py](/home/t3code/projects/aviaticket-review/src/avia/bot.py) | `run()` → `getUpdates` (стр. 2601) | Расширить `allowed_updates` до `["message", "callback_query", "pre_checkout_query", "my_chat_member"]` и маршрутизировать `pre_checkout_query`, `my_chat_member` и `msg.get("successful_payment")` |
| [src/avia/bot.py](/home/t3code/projects/aviaticket-review/src/avia/bot.py) | `handle()` / `handle_callback()` (стр. 1410, 2138) | Команды `/paysupport`, `/terms`, `/b2b`, админ-команда `/grant`; префиксы `pay:`, `b2b:` (до проверки `UI_PREFIXES`, не конфликтуют с `view:`, `sky:`, `board:`, `air:`, `note:`, `adm:`, `hist:`, `grp:`, `share:`) |
| [src/avia/bot.py](/home/t3code/projects/aviaticket-review/src/avia/bot.py) | `_try_charge_search()` (стр. 645), глубокий поиск (стр. 1143) | Брать лимит `daily_search_limit` из `billing.effective_for_user(chat_id)` и проверять `consume_deep_credit()` для глубокого поиска |
| [src/avia/dialog.py](/home/t3code/projects/aviaticket-review/src/avia/dialog.py) | `MAX_SUBSCRIPTIONS = 3` (стр. 50), стр. 729 и 795 | При `BILLING_ENABLED=1`: бесплатный лимит = `billing_free_subs` (1), не отбирать старые активные подписки (grandfathering), запрещать новый `flight_filter` на Free и показывать экран Trip Pass |
| [src/avia/subscriptions.py](/home/t3code/projects/aviaticket-review/src/avia/subscriptions.py) | `poll_interval_seconds()` (стр. 192), `due()` (стр. 524, 675) | Принимать опциональный параметр интервалов `(>30д, 8-30д, <=7д)` из `EffectiveTier` (Free: `120/90/45`, Trip Pass & B2B Старт: `60/45/30`, B2B Про: `45/30/20`) |
| [src/avia/scheduler.py](/home/t3code/projects/aviaticket-review/src/avia/scheduler.py) | `Scheduler.run_once()` (стр. 104, 180, 190) | 1) Сортировать группы по `(effective_tier_rank, min_depart, staleness)` с анти-голоданием (просрочка Free > 2× интервала поднимается к `tier 1`). 2) Писать `billing.record_check_result(sub.id, ok, now)` для гарантии 24 ч. 3) Для B2B проверять алерт «аномально дёшево» (≥15% от медианы) |
| [src/avia/group_store.py](/home/t3code/projects/aviaticket-review/src/avia/group_store.py) | `GROUP_LIMIT = 3` (стр. 17), `create()`, `migrate()` | Принимать динамический лимит из `billing` (`1` бесплатно + оплаченные до 3–5, или `trip_cap` для B2B + проверка `unique_route_cap`). В `migrate(old_id, new_id)` вызывать `billing.migrate_chat(old_id, new_id)` |
| [src/avia/group_cards.py](/home/t3code/projects/aviaticket-review/src/avia/group_cards.py) | `card()`, `_reason()` | 1) Добавлять кнопку `✨ Про-режим · 250 ⭐` на бесплатной карточке или бейдж плательщика / `branding_text` на платной. 2) Поддержать настраиваемый порог `3% / 5% / 10%` для платных поездок |
| [src/avia/group_delivery.py](/home/t3code/projects/aviaticket-review/src/avia/group_delivery.py) | `observe()` | Вызывать `billing.record_check_result()`; при `len(buyers) == adults` слать мягкое предложение остановить проверки (экономия фермы) |
| [src/avia/group_trips.py](/home/t3code/projects/aviaticket-review/src/avia/group_trips.py) | `GroupRouter.install()`, `message()`, `callback()` | Пробрасывать `pay:` и `b2b:` из групп в `BillingService` (сейчас `bot.handle_callback` отбрасывает не-приватные чаты); обрабатывать `my_chat_member` (`left`/`kicked` → `remove_chat`) |
| [src/avia/clouds/flow.py](/home/t3code/projects/aviaticket-review/src/avia/clouds/flow.py) | `UI_PREFIXES`, `COMMANDS` (стр. 38–39) | Не смешивать с `UI_PREFIXES` — оставить `pay:` / `b2b:` отдельным роутером, чтобы отключение `CLOUD_CARDS=0` не ломало оплату |
| [src/avia/admin_panel.py](/home/t3code/projects/aviaticket-review/src/avia/admin_panel.py) | `make_home_keyboard()` | Добавить кнопку `💰 Звёзды` (`adm:stars`) + `build_stars(ctx)` по макету из `copy-and-legal.md` |

---

## 6. Чеклист перед включением на проде (`BILLING_ENABLED=1`)

- [ ] Завершена и слита ветка `t3/group-trips`.
- [ ] Сделан бэкап, включён `DB_SINGLE=1`, проверена миграция `SCHEMA_VERSION` 2 → 3 и откат `db-rollback` на копии базы.
- [ ] Включён `SUB_PREFILTER=1` (с `TP_TOKEN`).
- [ ] Выполнены тесты биллинга:
  - длины всех `title` (≤ 32), `description` (≤ 255), `payload` (≤ 128 байт);
  - идемпотентность: повторный `successful_payment` с тем же `charge_id` не выдаёт двойной слот/срок;
  - гонка в беседе: два `pre_checkout_query` / два `successful_payment` на один `sub_id` → второй получает отказ или авто-refund;
  - апгрейд `trip_solo (100 ⭐)` → `trip_group (150 ⭐)` сохраняет срок и добавляет `+5` глубоких кредитов;
  - миграция `group → supergroup` сохраняет права на `sub` и обновляет `scope='chat'`;
  - выход плательщика из беседы не ломает Trip Pass;
  - гарантия 24 ч: 0 успешных проверок → предложение возврата; 1 успешная проверка → авто-возврат закрыт;
  - отмена B2B-автопродления сохраняет доступ до `valid_until`;
  - анти-голодание очереди в `scheduler.py` (Free не замирает под нагрузкой B2B);
  - grandfathering: старые активные 2–3 подписки работают до вылета при `billing_free_subs=1`.
- [ ] Живой прогон с админ-аккаунта: оплатить тестовый счёт на `1 ⭐` и вызвать `refundStarPayment` (проверить баланс и журнал `billing_audit`).
- [ ] Заполнен `BILLING_SUPPORT_CONTACT` и проверены команды `/paysupport` и `/terms`.
