# Выпуск 4: ветка `release-4`

**Задание:** выпуск 4, 2026-11-09: `main` владельца `24526ec` + `kt5-partial` `f971244` (`PARTIAL_NOT_FORMAT`), проверки перед передачей владельцу, файл для переноса, откат на `24526ec`. Порядок — как в выпуске 3 (`docs/audit/release_3.md` в ветке `release-3`). Код бота не менялся: только слияние, отчёт, скрипт проверки отката и плагин pytest, закрывающий сеть.

**Почему так.** Выпуск 3 закрыт: через 44 с после его выкладки прод заменили на `main` владельца. Сейчас на проде `24526ec7edd87766fec36f1918e14a11cf7554cb`. В нём `kt5-yandex` нет: у владельца свой онлайн-поиск id Яндекса, без флага. Наша работа 2 (`PARTIAL_NOT_FORMAT`) перенесена на `24526ec` веткой `kt5-partial` и принята (`~/avia-scale/work/docs/review/yandex.md`, «Проверка `kt5-partial` `f971244` — ПРИНЯТО»).

**База:** `24526ec`. Ветка `release-4`, worktree `~/avia-scale/release-4`. Только локально: без push и PR. Вливает и выкладывает владелец (`deploy/botctl.sh deploy`).
**Код выпуска** — merge-коммит `5066873`, его дерево совпадает с `f971244`. Коммит этого отчёта меняет только `docs/audit/`. Файл переноса (`release-4.bundle`) и его sha256 — в сообщении приёмщику: bundle создаётся после этого коммита.

**Итог проверок:**
- pytest при `PARTIAL_NOT_FORMAT` 0 и 1 — `1565 passed`; поймана одна попытка выйти в сеть (`hub.test`, тест владельца), к Яндексу 0.
- gate quick — 8/8.
- Откат на `24526ec` — код 0, 103/103.
- **gate full — код 1:** `A 100/8`, `card_sites.mean` 0.23, при повторе по П22 0.25 (порог 0.43). Код прода `24526ec` без выпуска падает так же: 0.25 и 0.25 (раздел «gate full»). Провал — от кода прода на этом симуляторе, не от `kt5-partial`.

## Как собрано

```
git -C ~/avia-scale/kt1-all worktree add -b release-4 ~/avia-scale/release-4 24526ec7edd87766fec36f1918e14a11cf7554cb
git -C ~/avia-scale/release-4 merge --no-ff f971244   # → 5066873 "Merge commit 'f971244' into release-4"
git -C ~/avia-scale/release-4 diff f971244 release-4 --stat   # пусто
```

- Объекты `24526ec` уже были в общем репозитории (ветка `kt5-partial` стоит на нём). Ничего не забиралось, сети не было.
- Конфликтов нет: `kt5-partial` стоит прямо на `24526ec`, `24526ec..f971244` — 4 линейных коммита.
- `git diff f971244 release-4 --stat` до коммита отчёта пуст. Деревья `5066873` и `f971244` одинаковые: `3e12d82a01f07fd117ba0365764517f592e6d550`.
- Родители `5066873`: `24526ec7edd8…` (первый) и `f971244c17aa…`.
- Против прода, `git diff --stat 24526ec release-4 -- src config deploy requirements.txt .env.example`: 3 файла, +86 −0 — `config.py` (+4), `parsers/yandex_travel.py` (+52), `pipeline.py` (+30). Всё остальное в коде — как на проде. `yandex_ids.py`, `statedb.py`, `backup.py`, `cli.py`, `metrics.py` не менялись.
- `git log --oneline 24526ec..release-4`: до коммита отчёта 5 коммитов (4 из `kt5-partial` и merge), с ним — 6.

## Что входит

| Ветка | SHA | Что даёт |
|---|---|---|
| `main` владельца — **на проде** | `24526ec` | всё, что сейчас работает на проде: выпуски 1 и 2, правка Озона `2f040ce`, справочник `places.json.gz`, онлайн-поиск id Яндекса без флага (`ff180f6`), City Travel (пробный сайт), выбор аэропорта, пропуск Туту и ttravel при аэропорте в запросе |
| `kt5-partial` (КТ5, работа 2) | `f971244` | флаг `PARTIAL_NOT_FORMAT`: незавершённая выдача yandex без офферов — «неполная выдача без офферов», без ложного снимка «формат выдачи мог измениться» |

Коммиты `kt5-partial`:
- `dd62cc4` — тесты работы 2 из `0ec0108`, только `tests/test_partial_not_format.py` (26 тестов), RED;
- `1de0d88` — `cherry-pick -x fc07b25`, конфликт только в `config.py`: оставлен файл владельца плюс поле, чтение из окружения и аргумент `partial_not_format`;
- `7241917` — `cherry-pick -x 8351068`: `results_pending` решает по последней порции ответа;
- `f971244` — `docs/audit/kt5_partial.md`.

Работа 1 из `kt5-yandex` (`YANDEX_IDS_ONLINE`) в выпуск **не входит**: у владельца свой поиск id. `git grep YANDEX_IDS_ONLINE` по `src`, `tests`, `config`, `deploy` в `release-4` пуст. Строка `YANDEX_IDS_ONLINE=…` в `.env`, если её кто-то оставил, ни на что не влияет.

Подробности — `docs/audit/kt5_partial.md`. `.env.example`, `config/`, `deploy/`, `requirements.txt`, схема баз выпуск не меняет.

## Что меняется сразу (флаг выключен)

**Ничего.** Против прода `24526ec` меняются только 86 добавленных строк `kt5-partial`, и при `PARTIAL_NOT_FORMAT=0` ни одна из них не меняет поведение:

- **Флаг.** `Settings.partial_not_format` по умолчанию `False` (`config.py:177`). `load_settings` включает его только значениями `1/true/yes/on` (`config.py:371`).
- **Пустая выдача.** В `_process_snapshot` добавлена локальная `parser_incomplete`, она ставится там же, где `partial`. Новая ветка «неполная выдача» — только при `settings.partial_not_format` (`pipeline.py:456–462`). Без флага `_results_pending` не вызывается: проверки идут через `and`, и первая уже ложна. При 0 — прежние снимок и `ParserEmptyError("формат выдачи мог измениться, …")`.
- **Парсер yandex.** Новая функция `results_pending` (`yandex_travel.py:360`) привязана к `parse_yandex_travel` (`yandex_travel.py:1219`). Зовёт её только новая ветка `pipeline.py`.
- **Поиск id Яндекса, схема БД, файлы в `state/`** не меняются.

Это же показывают проверки:
- A/B разработчика и приёмщика при флаге 0, `24526ec` против `7241917`: 12 снимков и `resolve_extra`, совпадение байт в байт (`kt5_partial.md`, `yandex.md`);
- в части А проверки отката незавершённая выдача yandex у release-4 без флага даёт то же, что у `24526ec`: «формат выдачи мог измениться» и один снимок;
- полный pytest — 1565 = 1539 (`24526ec`) + 26 (`test_partial_not_format.py`), тесты владельца не тронуты.

## Флаг выпуска 4

Флаги выпусков 1 и 2 — без изменений, их таблицы — в `docs/audit/release_1.md` и `release_2.md` (обе ветки в `24526ec` есть).

Включает владелец, через соединение `prod_open.sh`:
```
zsh prod_flag.sh set PARTIAL_NOT_FORMAT=1
```
Откат:
```
zsh prod_flag.sh unset PARTIAL_NOT_FORMAT
```
Скрипт лежит в `~/avia-scale/work/docs/review/`. `PARTIAL_NOT_FORMAT` есть в списке `ALLOWED` в `prod_flag_remote.sh` (проверил чтением, стр. 8). Скрипт кладёт копию `.env` в `state/.env.bak-<время>`, перезапускает `avia-bot`, печатает «Служба» и «Ошибок в логе после перезапуска». Код прода `24526ec` эту строку не читает.

| Флаг | По умолчанию | Что включает | Включить | Откатить | Что смотреть до и после |
|---|---|---|---|---|---|
| `PARTIAL_NOT_FORMAT` | `0` (включают `1/true/yes/on`) | 0 офферов, страница длиннее 200 символов, не капча, `results_complete` говорит «не готово», а `results_pending` видит, что выдача ещё грузится (есть только у yandex; решает последняя порция ответа, без порций — текст «Опрашиваем партнёров: N из M» с двоеточием) → ошибка «неполная выдача без офферов», снимка в `debug/` нет. Повтор на следующем телефоне и запись попытки — как раньше. У других сайтов, в том числе у нового `city_travel` владельца, `results_pending` нет — у них всё по-старому | `zsh prod_flag.sh set PARTIAL_NOT_FORMAT=1` | `zsh prod_flag.sh unset PARTIAL_NOT_FORMAT`; схема и файлы не менялись, строки «неполная выдача без офферов» в `site_runs` старый код читает как обычный текст ошибки (часть Б проверки отката) | **до:** за 6–8.11 — 8 снимков `debug/yandex_travel_empty_*`, из них 6 ложных (выдача ещё грузилась). **после, через сутки:** снимков yandex за сутки меньше примерно на 3/4. Оставшиеся — настоящие: завершённая выдача без рейсов или страница без JSON. В `site_runs.error` у yandex — строки «неполная выдача без офферов». Доля сборов yandex с ценами от этого флага не меняется |

## Откат выпуска целиком

**Итог: откат — на код прода `24526ec`. Он безопасен при обоих значениях `PARTIAL_NOT_FORMAT`. В базах и в `state/` ничего откатывать не нужно. Строку флага в `.env` старый код игнорирует. Файл кэша id Яндекса `state/yandex_ids_cache.json` (его пишет код владельца, он одинаковый в обоих) откат не трогает.**

`DB_SINGLE` этот откат не задевает: `statedb.py`, `backup.py`, `cli.py`, `metrics.py` в `24526ec` и `release-4` одинаковые, `db-rollback` не нужен.

Проверка — `docs/audit/release_4_rollback.py` на основе `release_3_rollback.py` из ветки `release-3` (в `24526ec` его нет). Каждая фаза — отдельный процесс со своим кодом в `PYTHONPATH`. Шаги фазы:
- настоящие `_run_search` (цены и «все упали») и `_run_deep_search`;
- `/stats`, 10 разделов `/admin`;
- прямые чтения и записи четырёх групп таблиц, таблица скоростей;
- **yandex:**
  - `resolve_extra` для MOW→ALA (таблица `STATIC_CITIES`); в части Б ещё ROV — из файла кэша id;
  - `_process_snapshot` на синтетической незавершённой выдаче (`cont` 1, 6 из 20, 0 рейсов, 1 КБ текста);
- `backup_all`, `prune`;
- контроль: поиск падает, перехват лога обязан увидеть `ERROR avia.bot: search failed`.

Со второй фазы части первым шагом идёт `markers_<предыдущая фаза>`: человек и метки строк предыдущей фазы видны этому коду.

Провал — исключение в шаге, `ERROR` вне контроля, таблица без новых строк, `integrity_check` не `ok`, любая попытка выйти в сеть, изменение файла кэша id (в части А — его появление).

Поиск и Telegram подменены, HTTP бота — `MockTransport` с отказом. В процессе фазы вдобавок все транспорты httpx заменены отказом со счётом — на случай системного прокси macOS. Окружение чистое: в фазу передаются только `PATH`, `HOME`, `LANG`, `TMPDIR`, флаг части и `YANDEX_IDS_CACHE`.

**Поиск id Яндекса в проверке.** Код владельца ищет id так: таблица → кэш в памяти → файл кэша → `GET https://suggests.avia.yandex.ru/v2/avia`. Путь к файлу — `YANDEX_IDS_CACHE` или `storage_dir/yandex_ids_cache.json`, для этого `get_cache_path` зовёт `load_settings`, а тот читает `.env`. Поэтому скрипт задаёт `YANDEX_IDS_CACHE=<каталог проверки>/state/yandex_ids_cache.json`, и шаг `yandex_ids` проверяет, что код читает именно этот файл. Коды берутся только из таблицы и из файла — в подсказки ни одна фаза не идёт.

```
cd ~/avia-scale/release-4
~/avia-scale/upstream/.venv/bin/python -B docs/audit/release_4_rollback.py --work <новый каталог>   # без прокси
```

Прогон 2026-11-09, 02:23:11–02:23:13, код `5066873` (рабочее дерево = `HEAD`, кроме новых файлов этого отчёта), скрипт — в том виде, в каком он в коммите отчёта, `OLD_REF` `24526ec`: **код выхода 0, 103 шага `ok` из 103** (16 + 17 + 17 в части А, 17 + 18 + 18 в части Б). Попыток выйти в сеть — 0 во всех шести фазах.

**Часть А — флаг выключен:** `new` (release-4) → `old` (`24526ec`, `git archive`) → `new2` (release-4).

| Фаза | Метки предыдущей фазы | Добавлено строк | yandex: MOW→ALA | Незавершённая выдача | Сеть | ERROR вне контроля | Контроль |
|---|---|---|---|---|---|---|---|
| `new` | — | users 4; searches 4, site_runs 8, attempts 2, price_timeline 1, parser_watch_state 1; price_history 4; subscriptions 1, sub_prices 1, notifications 1 | `c213/c22177` (таблица) | «формат выдачи мог измениться», снимок +1 | 0 | 0 | ✅ |
| `old` | `new`: все 7 | users 1; searches 4, site_runs 8, attempts 2, price_timeline 1; price_history 4; sub_prices 1, notifications 1 | то же | то же | 0 | 0 | ✅ |
| `new2` | `old`: все 7 | как у `old` | то же | то же | 0 | 0 | ✅ |

`integrity_check` четырёх файлов — `ok`. В `state/` после части А — только четыре базы: ни `yandex_ids_cache.json`, ни `avia.sqlite`.

**Часть Б — `PARTIAL_NOT_FORMAT=1` в окружении, как в `.env` после `prod_flag.sh set`.**

Скрипт сам, без сети, пишет `state/yandex_ids_cache.json` в формате владельца (`_write_disk_cache_entry`): `{"ROV": "c39"}`, sha256 `66fc5d1f165a1776`, 18 байт. Затем: `pnew` (release-4) → `pold` (`24526ec`, окружение и файл те же) → `pnew2` (release-4).

| Фаза | Метки предыдущей фазы | yandex: MOW→ALA, ROV | Незавершённая выдача | Сеть | файл кэша id после фазы | ERROR вне контроля |
|---|---|---|---|---|---|---|
| `pnew` | — | `c213/c22177`, `c39` из файла; url `fromId=c39&toId=c213` | «неполная выдача без офферов», снимков +0; строка с этим текстом записана в `site_runs` | 0 | не изменился | 0 |
| `pold` | `pnew`: все 7 | то же (код поиска id тот же) | «формат выдачи мог измениться», снимок +1 (флага не знает); `recent_errors` показывает строку «неполная выдача без офферов» | 0 | **не изменился** (sha256, размер и mtime те же) | 0 |
| `pnew2` | `pold`: все 7 | то же | как у `pnew`; строка `pnew` видна | 0 | не изменился | 0 |

`integrity_check` — `ok`. В `state/` после части Б — четыре базы и `yandex_ids_cache.json`, `avia.sqlite` нет. Добавленные строки — как в части А, плюс одна строка `site_runs` с новым текстом в `pnew`.

Первый прогон, 02:14:05–02:14:07, до правки docstring скрипта, дал то же самое: вывод совпал построчно, кроме меток времени.

**Проверка ловит поломку** (02:23:13–02:23:17, тем же скриптом):
- `--old-src` — копия `24526ec`, где `backup_all` удаляет `state/yandex_ids_cache.json`, код 1:
  - `pold: yandex_ids_cache.json изменился: {'sha256': '66fc5d1f165a1776', 'size': 18, …} → None`;
  - в `pnew2` файла нет, код владельца идёт за ROV в подсказки: 2 попытки `GET https://suggests.avia.yandex.ru/v2/avia` (попытка и повтор), обе отказаны заглушкой, шаг `yandex_ids` упал.
- `--net-probe` — каждая фаза ещё спрашивает id KRR (нет ни в таблице, ни в файле), код 1. Во всех шести фазах по 2 отказанные попытки к подсказкам, `RuntimeError('Ошибка сети при запросе подсказок Яндекса для KRR: сеть запрещена в проверке отката')`. Так видно, что заглушка ловит онлайн-поиск владельца в обоих кодах.

**Как откатить выпуск** (на Маке владельца):
1. По желанию сначала `zsh prod_flag.sh unset PARTIAL_NOT_FORMAT`. Для `24526ec` это не обязательно: строку он не читает.
2. `git switch --detach 24526ec`, затем `./deploy/botctl.sh deploy`. Шаг `rsync --delete` уберёт 86 строк `kt5-partial`, а `state/`, `debug/` и `.env` не тронет.
3. Обратно — снова `deploy` с `release-4`.

## Проверки

Все — без прокси (`env -u` всех `*_proxy`), `PYTHONDONTWRITEBYTECODE=1`. Флаги выпусков 1–4 сняты `env -u`, кроме прогона pytest с `PARTIAL_NOT_FORMAT=1`. Перед каждым прогоном `pgrep -f '[l]oadtest\.(run|gate)|[-]m pytest'` пуст. Ждал через Monitor с until-циклом.

### pytest

`~/avia-scale/upstream/.venv/bin/python -m pytest -q -p no:cacheprovider -p nonet_rel4` на `5066873`.

Плагин `nonet_rel4` лежит в `docs/audit/release_4_nonet/` вместе со своим контролем. Это байт-в-байт копии файлов, с которыми шли прогоны (`cmp`). Как повторить:
```
cd ~/avia-scale/release-4/docs/audit/release_4_nonet && PYTHONPATH=.:../../../src <venv>/bin/python -m pytest -q -p no:cacheprovider -p nonet_rel4 test_nonet_control.py
cd ~/avia-scale/release-4 && PYTHONPATH=docs/audit/release_4_nonet <venv>/bin/python -m pytest -q -p no:cacheprovider -p nonet_rel4
```
В отличие от `noyandex_rel3` выпуска 3, плагин закрывает **всю** сеть, кроме loopback, тремя слоями, и пишет каждую попытку с именем теста:
1. транспорты httpx — запрос к любому хосту, кроме `localhost`, `127.0.0.0/8`, `::1`, отказан до соединения, и прямо, и через прокси;
2. `socket.getaddrinfo`, `gethostbyname`, `gethostbyname_ex` — любое имя, кроме loopback и IP-литералов, не резолвится;
3. `socket.socket.connect` и `connect_ex` — адрес не из loopback отказан, и порт системного прокси macOS на loopback (`12334`) тоже.

Заглушки тестов (`MockTransport`, `ASGITransport`, подменённый `AsyncClient.send`) до плагина не доходят и в счёт не идут.

Перед полными прогонами — контроль плагина, 10 тестов: `10 passed in 0.47s` в 02:11:03. Тесты, которые могли бы выйти в сеть, идут под заглушками, которые пишут вызов и падают (`_socket.getaddrinfo`, настоящие `connect`/`getaddrinfo` плагина). Под ними:
- `yandex_ids.resolve("KRR")` владельца — настоящий путь бота при системном прокси: 2 отказа в транспорте (попытка и повтор), `RuntimeError("Ошибка сети…")`, файл кэша не записан;
- `loop.getaddrinfo` для `suggests.avia.yandex.ru` — отказан;
- клиент с явным прокси — отказан;
- `POST https://hub.test/…` — отказан;
- `connect` к `192.0.2.1:443` и к системному прокси `127.0.0.1:12334` — отказаны;
- соединение с локальным сервером на `127.0.0.1` проходит.

| прогон | время | итог | отказано попыток | из них к Яндексу |
|---|---|---|---|---|
| `PARTIAL_NOT_FORMAT` снят (0) | 02:11:03–02:12:10 | `1565 passed, 3 skipped, 6 xfailed in 66.62s (0:01:06)` | 1 | **0** |
| `PARTIAL_NOT_FORMAT=1` | 02:12:10–02:13:17 | `1565 passed, 3 skipped, 6 xfailed in 65.76s (0:01:05)` | 1 | **0** |

- Единственная попытка в обоих прогонах: `httpx POST https://hub.test/api/devices/only_one/fetch_jobs <- tests/test_speed_routing.py::test_no_duplicate_failure_record_on_last_candidate (call)`. Это тест владельца, к выпуску отношения не имеет; он тот же, что у разработчика и приёмщика.
- 1565 — как у разработчика и приёмщика на `f971244`.
- Флаг из окружения видят только тесты, которые зовут `load_settings()`. Тесты с `Settings(...)` получают значение по умолчанию.
- pytest сам создаёт в worktree игнорируемые `state/` и `debug/recon/`, как на `24526ec` (`kt5_partial.md`). `yandex_ids_cache.json` там нет.

### Симулятор и поиск id Яндекса

У владельца поиск id Яндекса работает без флага, поэтому перед gate я проверил по коду, не пойдёт ли симулятор в настоящие подсказки:
- маршрут симулятора один — MOW→LED (`loadtest/vusers.py`, `RouteChooser`); оба кода есть в `STATIC_CITIES`, до подсказок дело не доходит;
- даже если бы дошло: `loadtest/run.py:_patch` ставит свой роутер транспортом каждого `httpx.AsyncClient` без явного транспорта, а роутер знает только `api.telegram.org` и `droidhub.mock`, на остальное — `ConnectError("no route to …")`. `yandex_ids._build_client` создаёт `httpx.AsyncClient` без транспорта;
- в `src` нет других путей в сеть мимо `httpx.AsyncClient`: ни `httpx.Client`, ни `urllib`, ни `requests`, ни `aiohttp`; `playwright` и `fetch_snapshot` симулятор подменяет.

После прогонов: в журналах симулятора (поле `log` JSON) нет ни `suggests`, ни `no route`; файл `yandex_ids_cache.json` не появился ни в `~/avia-scale/kt0-up`, ни в `~/avia-scale/release-4`.

### gate quick, флаг выключен

`cd ~/avia-scale/kt0-up && PYTHONPATH=~/avia-scale/release-4/src:~/avia-scale/kt0-up .venv/bin/python -m loadtest.gate --profile quick --tag _rel4 --results ~/avia-scale/release-4/.sim_results`. `kt0-up` — `8f92434`, код `5066873`. 02:14:44–02:15:13, **код 0, 8/8**.

| прогон | метрика | порог | факт | ok |
|---|---|---|---|---|
| A 10/2 | card_latency.n | ≥ 10 | 10 | ok |
| A 10/2 | card_latency.p95 | ≤ 103 | 90.2 | ok |
| A 10/2 | card_latency.max | ≤ 103 | 90.2 | ok |
| A 10/2 | card_sites.mean | ≥ 0.81 | 0.9 | ok |
| A 50/4 | card_latency.n | ≥ 50 | 50 | ok |
| A 50/4 | card_latency.p95 | ≤ 104 | 90.4 | ok |
| A 50/4 | card_latency.max | ≤ 110 | 90.6 | ok |
| A 50/4 | card_sites.mean | ≥ 0.55 | 0.62 | ok |

### gate full, флаг выключен — **провал, такой же, как у прода `24526ec`**

`--profile full --tag _rel4`, код `5066873`. 02:15:13–02:17:17, **код 1**. Gate сам повторил прогоны за порогом по П22 (JSON `*_rel4_r2.json`). После повтора за порогом остался `A 100/8`, `card_sites.mean`.

| прогон | метрика | порог | 1-й прогон | повтор (П22) | ok |
|---|---|---|---|---|---|
| A 100/8 | card_latency.n | ≥ 90 | 100 | 100 | ok |
| A 100/8 | card_latency.p95 | ≤ 104 | 90.1 | 90.5 | ok |
| A 100/8 | card_latency.max | ≤ 109 | 90.3 | 90.9 | ok |
| A 100/8 | card_sites.mean | ≥ 0.43 | **0.23** | **0.25** | **НЕТ** |
| A 50/8 prod | card_latency.n | ≥ 50 | 50 | — | ok |
| A 50/8 prod | card_latency.p95 | ≤ 105 | 91.9 | — | ok |
| A 50/8 prod | card_latency.max | ≤ 106 | 92.2 | — | ok |
| A 50/8 prod | card_sites.mean | ≥ 0.97 | 1.24 | — | ok |
| A 100/8 prod | card_latency.n | ≥ 95 | 100 | 100 | ok |
| A 100/8 prod | card_latency.p95 | ≤ 105 | 91.4 | 91.3 | ok |
| A 100/8 prod | card_latency.max | ≤ 109 | 91.6 | 93.4 | ok |
| A 100/8 prod | card_sites.mean | ≥ 0.84 | 0.82 (НЕТ) | 1.07 | ok после повтора |

Задержка карточки везде в норме, ниже порога — только доля сайтов с ценами в первой карточке.

**Тот же gate на коде прода `24526ec`.** Чтобы понять, выпуск это или код владельца, я прогнал quick и full на `24526ec` без `kt5-partial`. Код — локальный клон `git clone --shared --no-checkout ~/avia-scale/aviaticket` в scratchpad, `checkout --detach 24526ec`: gate проверяет базу через git, а копия `git archive` (первая попытка, 02:18:02) git-деревом не была, и gate остановился с кодом 2 без прогонов. Остальное — как у release-4: `kt0-up` `8f92434`, флаги сняты, `--tag _base4`, JSON в scratchpad.

| прогон | метрика | порог | `24526ec` 1-й / повтор | release-4 1-й / повтор |
|---|---|---|---|---|
| quick A 10/2 | p95 / max / card_sites | ≤ 103 / ≤ 103 / ≥ 0.81 | 90.1 / 90.1 / 0.9 | 90.2 / 90.2 / 0.9 |
| quick A 50/4 | p95 / max / card_sites | ≤ 104 / ≤ 110 / ≥ 0.55 | 90.4 / 90.6 / 0.62 | 90.4 / 90.6 / 0.62 |
| full A 100/8 | card_sites.mean | ≥ 0.43 | **0.25 / 0.25** | **0.23 / 0.25** |
| full A 50/8 prod | card_sites.mean | ≥ 0.97 | 1.6 | 1.24 |
| full A 100/8 prod | card_sites.mean | ≥ 0.84 | 0.70 / 0.87 | 0.82 / 1.07 |

quick у `24526ec` — код 0, 8/8 (02:18:54–02:19:17). full — **код 1, тот же провал** (02:19:17–02:21:27). Повтор `A 100/8` у release-4 по сайтам совпал с обоими прогонами `24526ec` штука в штуку: ttravel 0, tutu 1, kupibilet 1, yandex 4, aviasales 19 сборов с ценами из 100. **Провал не от выпуска: код прода сам не проходит профиль full на этом симуляторе.**

Что изменилось против выпуска 3 (`A 100/8`, `card_sites.mean` 0.51), по JSON:
- ttravel в `24526ec` снова в боевом режиме (`b4909d2`, `config/sites.yaml`: убран `stage: trial`). В прогонах без реестра прода мок-хаб не знает его телефонов (`redmi9t,huawei2,galaxya12`) и отвечает `404 unknown device` — 100 раз за прогон. В прогонах `prod` телефоны есть, ttravel даёт цены в 4 сборах из 100;
- сборов aviasales с ценами — 18–19 из 100 против 48 в выпуске 3;
- в журнале новые `ERROR asyncio: Task exception was never retrieved` — 24–26 за прогон `A 100/8`, 7 в quick A 50/4. У `24526ec` столько же. Текста исключения в JSON нет: симулятор хранит только первую строку записи.

Глубже я не разбирал: это код владельца и симулятор, не выпуск. Пороги профиля сняты на базе `9ba5ae3`, где ttravel в живых поисках не было. Решение — за приёмщиком: пересобрать пороги или научить мок-хаб телефонам ttravel.

После всех прогонов `git -C ~/avia-scale/kt0-up status --short` пуст.

## Что не сделано и не проверено

- **gate full не прошёл** — `A 100/8`, `card_sites.mean` 0.23 и 0.25 при пороге 0.43. Так же падает код прода `24526ec` без выпуска (выше). Причину в коде владельца и симуляторе я не разбирал.
- **Push и PR** — нельзя по заданию.
- **Прод.** Что на проде `24526ec`, я знаю из задания: сеть и VPS не трогал, с GitHub не сверял.
- **Gate с `PARTIAL_NOT_FORMAT=1`** не гонял, как в задании.
- **Проверка отката** — на заглушках поиска и Telegram. Незавершённая выдача в ней синтетическая, как в тестах `kt5-partial`. Повтор на следующем телефоне я не перепроверял: это `test_live_partial_retries_on_next_phone` (зелёный в обоих прогонах).
- **Онлайн-поиск id Яндекса владельца** не проверялся: он на проде с `24526ec` и в выпуск не входит. Я проверил только, что ни pytest, ни симулятор, ни проверка отката в подсказки не ходят: pytest — плагин `nonet_rel4` (к Яндексу 0), симулятор — по коду и по журналам, откат — заглушка транспорта (0 попыток, мутация `--net-probe` ловится).
- **Чужое не трогал:** `kt*`, `release-1..3`, `kt0-up`, `work`, `upstream`, `aviaticket`. Базовый клон `24526ec` и копии кода для отката лежат в scratchpad сессии; клон `--shared` только читает объекты `~/avia-scale/aviaticket`.
- **`.sim_results/`** в `.gitignore` нет. JSON gate лежит в `~/avia-scale/release-4/.sim_results`, в git не попадает.
