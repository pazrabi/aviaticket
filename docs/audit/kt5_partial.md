# КТ5: перенос работы 2 (PARTIAL_NOT_FORMAT) на main владельца

Ветка `kt5-partial` от `main` владельца `24526ec7edd87766fec36f1918e14a11cf7554cb`. Коммиты
владельца взяты без сети, из копии приёмщика (`FETCH_HEAD` = `24526ec…`). Переносится только
работа 2 из `kt5-yandex`. Работа 1 (`YANDEX_IDS_ONLINE`) не переносится: у владельца свой онлайн-поиск
id Яндекса (`ff180f6`, без флага, с кодами аэропортов). `yandex_ids.py` не тронут. Пушей нет.

| коммит | что | откуда |
|---|---|---|
| `dd62cc4` | тесты работы 2 (RED) | `0ec0108`, только `tests/test_partial_not_format.py` |
| `1de0d88` | `PARTIAL_NOT_FORMAT` | `cherry-pick -x fc07b25`, конфликт в `config.py` |
| `7241917` | `results_pending` по последней порции | `cherry-pick -x 8351068`, без конфликтов |
| этот отчёт | `docs/audit/kt5_partial.md` | — |

Дифф `24526ec..7241917`: 4 файла, +484 −0.

| файл | + | − |
|---|---|---|
| `src/avia/config.py` | 4 | 0 |
| `src/avia/parsers/yandex_travel.py` | 52 | 0 |
| `src/avia/pipeline.py` | 30 | 0 |
| `tests/test_partial_not_format.py` | 398 | 0 |

`yandex_travel.py` и `tests/test_partial_not_format.py` на `7241917` совпадают с `kt5-yandex` `8351068`
байт в байт (`cmp`). Владелец эти файлы с `6f61bcd` не менял.

## Как переносилось

1. `dd62cc4`. Из `0ec0108` взят один файл: `git checkout 0ec0108 -- tests/test_partial_not_format.py`. Тесты
   работы 1 (`test_yandex_ids_online.py`) и фикстуры подсказок (`suggest_*.json`) остались в `kt5-yandex`.
   Целиком `cherry-pick` не подходил: пришлось бы удалять из индекса и с диска четыре лишних файла.
   Строка `(cherry picked from commit 0ec0108…, only tests/test_partial_not_format.py)` вписана вручную.
2. `1de0d88` = `git cherry-pick -x fc07b25`. Конфликт только в `src/avia/config.py`, в трёх местах: поле
   `Settings`, чтение из окружения, аргумент `Settings(...)`.
3. `7241917` = `git cherry-pick -x 8351068`, без конфликтов. Коммит переделан через `reset --soft HEAD~1`
   и `commit`, чтобы перед ним прошёл `secret_scan.sh`, а `Co-Authored-By` стоял последней строкой. Потом
   `--amend`, только текст: вернул исходное описание `8351068`.

## Конфликты и как решены

**`config.py`.** В `fc07b25` строки `partial_not_format` стоят вплотную к строкам `yandex_ids_online`
из работы 1 (`e9445ec`). У владельца строк `yandex_ids_online` нет, поэтому git не нашёл контекст. Своих
полей владелец в этих местах не добавлял: его `airports: bool = True` — в `SiteConfig` (стр. 59–60), в
стороне. Решение: файл владельца как есть плюс только `partial_not_format`:

- поле `partial_not_format: bool = False` после `debug_snapshots_max` (стр. 176–177);
- `partial_not_format = os.getenv("PARTIAL_NOT_FORMAT", "0")…in ("1", "true", "yes", "on")` (стр. 371);
- `partial_not_format=partial_not_format` в `Settings(...)` (стр. 553).

`yandex_ids_online` не перенесён. Добавленные и удалённые строки `config.py` совпали с `fc07b25`
(сравнение `+/-` строк `git show` против `git diff`).

**`pipeline.py`** применился без конфликта, строки `+/-` те же, что в `fc07b25`. По смыслу правки владельца
работу 2 не задевают:

- `resolve_extra` теперь ждёт `yandex_ids.resolve(...)`;
- в `search` появилась ветка «сайт не ищет по отдельному аэропорту»;
- добавлены импорты `is_airport` и `yandex_ids`.

Работа 2 меняет только `_process_snapshot` (локальная `parser_incomplete` и ветка перед
`_save_empty_snapshot`), константу `PARTIAL_NO_OFFERS_ERROR` и новую `_results_pending`. `Callable` и
`Snapshot` уже импортированы у владельца.

**`yandex_travel.py`** — без конфликта: владелец файл не менял.

Новый парсер владельца `city_travel` имеет `results_complete`, но не `results_pending`. При флаге 1 его
пустые незавершённые страницы остаются «формат выдачи мог измениться» со снимком, как у остальных
сайтов, кроме yandex.

Других мест, где код читает текст «формат выдачи…», в `src/avia` владельца нет (grep). `health.py`,
`speed.py`, `parser_watch.py` и `collector.py` владелец с `6f61bcd` не менял.

## Флаг

`PARTIAL_NOT_FORMAT`, по умолчанию 0. Флаг уже есть в списке `ALLOWED` в `prod_flag_remote.sh`.

```
zsh prod_flag.sh set PARTIAL_NOT_FORMAT=1      # включить
zsh prod_flag.sh unset PARTIAL_NOT_FORMAT      # откатить
```

При 1, 0 офферах, странице длиннее 200 символов и не капче:

- если `results_complete` False **и** `results_pending` True, — `ParserEmptyError("неполная выдача без офферов")`,
  снимок в `debug/` не пишется;
- иначе — как раньше: снимок и «формат выдачи мог измениться, 0 вариантов при непустой странице».

`results_pending` есть только у yandex. Решает последняя порция `/api/avia/search/results`: распознана
и в ней `cont` не null или `progress.current < progress.all`. Без порций признак берётся из текста
«Опрашиваем партнёров: N из M» при N < M. Нужно двоеточие: без него признака нет и ответ
по-старому — «формат» со снимком (A/B, сценарий `pending_text_no_colon`). Если последняя порция не
распознана, признака тоже нет. Повтор на следующем телефоне и запись попытки (`empty`) не менялись
(тест `test_live_partial_retries_on_next_phone[True/False]`). Подробно — `docs/audit/kt5_yandex.md`
в ветке `kt5-yandex`, раздел «Работа 2».

## RED / GREEN

RED — тесты работы 2 (`0ec0108`) на `24526ec` без переноса кода, 09.11 01:56:12, вывод как есть:

```
______________ ERROR collecting tests/test_partial_not_format.py _______________
ImportError while importing test module '/Users/a1/avia-scale/kt5-partial/tests/test_partial_not_format.py'.
Hint: make sure your test modules/packages have valid Python names.
Traceback:
../../.local/share/uv/python/cpython-3.12.13-macos-aarch64-none/lib/python3.12/importlib/__init__.py:90: in import_module
    return _bootstrap._gcd_import(name[level:], package, level)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
tests/test_partial_not_format.py:21: in <module>
    from avia.parsers.yandex_travel import results_complete, results_pending
E   ImportError: cannot import name 'results_pending' from 'avia.parsers.yandex_travel' (/Users/a1/avia-scale/kt5-partial/src/avia/parsers/yandex_travel.py)
no_external_net: поймано обращений 0; по видам {}; тестов 0
=========================== short test summary info ============================
ERROR tests/test_partial_not_format.py
!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
1 error in 0.17s
```

GREEN — `tests/test_partial_not_format.py` на `7241917` три раза подряд (`PARTIAL_NOT_FORMAT=0`) и раз при 1:

```
01:58:00  26 passed in 0.29s   no_external_net: поймано обращений 0
01:58:00  26 passed in 0.27s   no_external_net: поймано обращений 0
01:58:01  26 passed in 0.36s   no_external_net: поймано обращений 0
01:58:02  26 passed in 0.22s   (PARTIAL_NOT_FORMAT=1) поймано обращений 0
```

## pytest

Без прокси (`env -u ALL_PROXY -u all_proxy -u HTTP_PROXY -u http_proxy -u HTTPS_PROXY -u https_proxy`),
`PYTHONDONTWRITEBYTECODE=1`, `python -B`, `~/avia-scale/upstream/.venv`, `-p no:cacheprovider`. Перед
каждым прогоном `pgrep -f '[l]oadtest\.(run|gate)|[-]m pytest'` пуст.

```
# 7241917, PARTIAL_NOT_FORMAT=0, 09.11 01:58:10–01:59:18
no_external_net: поймано обращений 1; по видам {"httpx-async": 1}; тестов 1
    1  tests/test_speed_routing.py::test_no_duplicate_failure_record_on_last_candidate
1565 passed, 3 skipped, 6 xfailed in 67.08s (0:01:07)
# 7241917, PARTIAL_NOT_FORMAT=1, 09.11 01:59:18–02:00:26
no_external_net: поймано обращений 1; по видам {"httpx-async": 1}; тестов 1
    1  tests/test_speed_routing.py::test_no_duplicate_failure_record_on_last_candidate
1565 passed, 3 skipped, 6 xfailed in 67.36s (0:01:07)
```

Для сравнения — тот же прогон на `24526ec` без переноса (дерево `git archive`, тот же плагин):

```
# 24526ec, 09.11 02:01:02–02:02:09
no_external_net: поймано обращений 1; по видам {"httpx-async": 1}; тестов 1
    1  tests/test_speed_routing.py::test_no_duplicate_failure_record_on_last_candidate
1539 passed, 3 skipped, 6 xfailed in 66.16s (0:01:06)
```

1565 = 1539 (владелец, `24526ec`) + 26 тестов работы 2. Флаг из окружения видят только тесты, которые
вызывают `load_settings()`. Тесты с `Settings(...)` получают значение по умолчанию; тесты работы 2 ставят
флаг явно (`Settings(..., partial_not_format=…)`), а чтение из окружения проверяют отдельно через `load_settings()`.

## Сеть в тестах: что закрыто и что поймано

Плагин pytest `no_external_net` (в scratchpad сессии, в репозиторий не входит) закрывает сеть в трёх местах:

1. **Транспорт httpx**: `HTTPTransport.handle_request` и `AsyncHTTPTransport.handle_async_request`. Любой хост,
   кроме loopback, получает `httpx.ConnectError`. Проверяется адрес назначения запроса, а не адрес соединения.
   Поэтому системный прокси macOS не помогает: `scutil --proxy` — HTTP/HTTPS/SOCKS `127.0.0.1:12334`.
2. **Сокеты**: `socket.connect` и `connect_ex` к не-loopback адресам и к порту прокси 12334 на loopback.
3. **DNS**: `socket.getaddrinfo` для не-локальных имён.

Самопроверка плагина — 4 passed, только на зарезервированных адресах (`example.invalid`, `192.0.2.1`), в двух
режимах: прокси из `HTTPS_PROXY=http://127.0.0.1:12334` и без переменных. В обоих режимах поймано 5
обращений из 5: httpx sync и async, сокет, DNS, порт прокси. Запросы к `127.0.0.1` проходят.

Поймано за оба полных прогона — по **1** обращению, одно и то же:

- `POST https://hub.test/api/devices/only_one/fetch_jobs`;
- тест владельца `tests/test_speed_routing.py::test_no_duplicate_failure_record_on_last_candidate`.

Это телефонный хаб из настроек теста (`droidhub_url="https://hub.test"`, зарезервированный домен `.test`), не
Яндекс. Код работы 2 к нему не причастен. Тест проходит и без сети: он ждёт неудачу сбора.

Обращений к `suggests.avia.yandex.ru` и любым адресам Яндекса — **0**, хотя онлайн-поиск id владельца
работает без флага. Тесты работы 2 берут MOW и ALA из `STATIC_CITIES`. Тесты владельца на поиск id
(`test_yandex_ids.py`, `test_yandex_ids_dynamic.py`) подставляют `httpx.MockTransport` через
`avia.yandex_ids._build_client` и кэш во временный файл (`YANDEX_IDS_CACHE`), поэтому в настоящий транспорт
не попадают. Тот же единственный пойманный запрос есть и на `24526ec` без переноса (раздел «pytest»). Настоящих
запросов не было: пойманное обрывается до соединения.

## Флаг 0 — как 24526ec

**По коду** (`git diff 24526ec 7241917 -- src`, только добавления):

- `config.py`: новое поле, по умолчанию False, и чтение `PARTIAL_NOT_FORMAT`;
- `yandex_travel.py`: новые `_PARTNERS_PROGRESS`, `_is_number`, `_results_chunk`, `results_pending` и
  атрибут `parse_yandex_travel.results_pending`. Атрибут читает только новая `_results_pending`;
- `pipeline.py`: константа и `_results_pending`; в `_process_snapshot` — присваивание локальной
  `parser_incomplete` и `if getattr(settings, "partial_not_format", False) and …`. При 0 условие ложно на
  первом операнде, `_results_pending` не вызывается, дальше прежний путь со снимком.

**A/B** (скрипт `ab_partial.py` в scratchpad). Деревья `git archive 24526ec` и `git archive 7241917`, чистое
окружение (`env -i`), `.env` в архивах нет. Флаг берётся из окружения через `load_settings()`.

12 снимков yandex через `_process_snapshot`:

- грузится (`cont` 1, 6/20);
- грузится по тексту с двоеточием;
- то же без двоеточия;
- завершена пустая;
- завершена после трёх порций;
- последняя порция не JSON;
- последняя порция `status: error`;
- страница ошибки 492 символа;
- короткая;
- с билетами (две фикстуры);
- капча.

Плюс `resolve_extra` MOW→ALA.

- `PARTIAL_NOT_FORMAT=0`: stdout `24526ec` и `7241917` совпали байт в байт (`cmp`, 20634 байта). Сетевых
  вызовов 0, плагин поймал 0.
- `PARTIAL_NOT_FORMAT=1` на `7241917` отличается ровно в двух сценариях, `pending` и `pending_text`:
  «неполная выдача без офферов», `debug_files: []`. Остальные 10 — как при 0. `24526ec` при 1 даёт тот же
  вывод, что при 0: поля там нет.

## Что смотреть владельцу после включения

- Снимков `debug/yandex_travel_empty_*` за сутки должно стать меньше примерно на 6 из 8. Те, что
  остались, — настоящие: завершённая выдача без рейсов или страница без JSON.
- `site_runs.error = 'неполная выдача без офферов'` у yandex — сколько их и успевает ли повтор на другом
  телефоне. Доля сборов с ценами от этого флага не меняется: `ok`, `partial`, `offers` те же.

## Что не сделано

- RED — ошибка сбора (ImportError), а не падения отдельных тестов. На `24526ec` нет `results_pending`.
- gate (`kt0-up`) не запускался: в задании его нет.
- Мутации на `kt5-partial` не повторял. Код работы 2 тот же, что на `kt5-yandex` (`cmp` по
  `yandex_travel.py` и тестам; `pipeline.py` и `config.py` — те же строки `+/-`). Мутации там — 11, все ловятся.
- Обращение теста владельца к `hub.test` не трогал: это не работа 2.
- Полный pytest оставляет в рабочем каталоге игнорируемые git файлы:
  - `state/history.sqlite`;
  - `state/forecast/report.json`;
  - `debug/recon/aviasales/index.txt` и `page.txt`.

  Так же и на `24526ec` без переноса (в дереве `git archive`), и раньше в `kt5-yandex`: это тесты владельца,
  не работа 2. Файлы не удалял, в коммиты они не попали (`.gitignore`).
