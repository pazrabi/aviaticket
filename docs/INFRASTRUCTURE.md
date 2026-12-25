# Инфраструктура и эксплуатация Aviaticket (`avia-bot`)

Актуальная схема продакшена после консолидации флота, добавления `aviakassa` и `google_flights` (SerpApi) и перехода на самоадаптивный оркестратор.

## 1. Серверы и роли

| Узел | IP | Роль | Активные systemd-юниты | Рабочие каталоги |
|---|---|---|---|---|
| **Москва** | `31.57.19.206` | Telegram-бот, координатор, SQLite-базы, локальный Chromium (`chrome:moscow` → `aviakassa`) | `avia-bot.service`, `avia-bot-egress.service` | `/home/avia/avia-bot` |
| **Болгария** | `104.152.48.201` | DroidHub для Android-телефонов + серверный Chromium (`chrome:bulgaria` → `city_travel`) | `droidhub.service`, `avia-droidhub-tunnel.service`, `avia-chrome-worker.socket`, `avia-chrome-link.service` | `/opt/droidhub`, `/home/aviachrome` |
| **Нью-Джерси** | `162.35.36.219` | Серверный Chromium (`chrome:nj` → `city_travel`) | `avia-chrome-worker.socket`, `avia-chrome-link.service` | `/home/aviachrome` |

### Каналы связи (reverse Unix sockets)
- Все удалённые узлы (`bulgaria`, `nj`) подключаются к Москве сами через `avia-chrome-link.service` и выставляют локальные Unix-сокеты на Москве:
  - `/run/avia-chrome-bulgaria/worker.sock`
  - `/run/avia-chrome-nj/worker.sock`
- DroidHub проброшен аналогично через `avia-droidhub-tunnel.service`.

## 2. Источники цен (9 активных)

| Сайт | Тип | Где работает | Особенности |
|---|---|---|---|
| `aviasales` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=10s` |
| `kupibilet` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=3s` |
| `yandex_travel` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=12s`, `deep` до `"cont":null` |
| `tutu` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=3s`, `airports: false` |
| `ozon_travel` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=4s` |
| `ttravel` | browser (JSON) | Телефоны (`phone: auto`) | `fast_stop`, `stable=3s`, `airports: false` |
| `city_travel` | browser (text) | `chrome:nj`, `chrome:bulgaria` + резерв телефоны | Не отбирает телефоны у телефонных сайтов, пока сервер здоров |
| `aviakassa` | browser (JSON) | `chrome:moscow` (`phone: ""`) | Ранний выход по `/api/v4/avia/search/get-recommendations`, адаптивный `job_timeout=70s`, включает Победу |
| `google_flights` | `api` (SerpApi) | Прямой HTTPS с Москвы (вне браузерного семафора) | По умолчанию `SERPAPI_LIVE_ONLY=1` и `SERPAPI_INTL_ONLY=1` (экономия бесплатной квоты 250/мес) |

## 3. Телефоны и самоадаптация флота

- В `config/sites.yaml` у всех телефонных сайтов прописано `phone: "auto"`, а в `.env` — пустой `DROIDHUB_DEVICES=`.
- Активный состав телефонов (сейчас: `redmi9t`, `huawei`, `galaxya12`) хранится в `/home/avia/avia-bot/state/phones.json` и синхронизируется с DroidHub автоматически.
- При добавлении или удалении телефона **конфиг править не нужно**:
  - пока телефонов меньше, чем телефонных сайтов (`tight_fleet`), оркестратор автоматически сжимает `patience` до ≤3 с и отключает `hedge`, чтобы каждый телефон работал на свой сайт;
  - при росте пула до ≥ числа сайтов `hedge` и полный `patience` включаются автоматически;
  - узлы после карантина (`awaiting_trial`) проверяются в фоне (`priority=2`), а не на живых пользователях.

## 4. Ключевые флаги `/home/avia/avia-bot/.env`

- `CHROME_WORKERS` — JSON-карта серверных Chromium-узлов (`moscow`: `aviakassa`; `bulgaria`/`nj`: `city_travel`).
- `SEARCH_PARALLEL_LIVE=12` — параллельность живого поиска (API-источники идут вне семафора).
- `CARD_EARLY=1`, `CARD_EARLY_SECONDS=28` — ранняя карточка пользователю.
- `FRESH_MAX_AGE_SECONDS=300`, `DEEP_REUSE_COMPLETE=1` — переиспользование свежих результатов (в `deep` — только полных `partial=False`).
- `SERPAPI_KEY`, `SERPAPI_LIVE_ONLY=1`, `SERPAPI_INTL_ONLY=1` — настройки Google Flights.
- `TP_PREVIEW=1`, `TP_PREVIEW_FRESH_ONLY=1` — ориентир цены из Travelpayouts.

## 5. Типовые команды обслуживания

```bash
# Статус бота на Москве
systemctl status avia-bot.service
journalctl -u avia-bot.service -n 50 --no-pager

# Проверка сокетов удалённых Chromium-узлов на Москве
ls -la /run/avia-chrome-*/worker.sock

# Проверка баз SQLite (целостность)
sqlite3 /home/avia/avia-bot/state/metrics.sqlite 'PRAGMA quick_check;'
sqlite3 /home/avia/avia-bot/state/history.sqlite 'PRAGMA quick_check;'
```
