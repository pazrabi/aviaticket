#!/usr/bin/env python3
"""Выпуск 4: откат кода на прод (`24526ec`) при PARTIAL_NOT_FORMAT=0 и при PARTIAL_NOT_FORMAT=1.

`24526ec` — main владельца, выложенный на прод; release-4 = `24526ec` + `kt5-partial` (`f971244`).
Основа — `docs/audit/release_3_rollback.py` из ветки `release-3` (в `24526ec` его нет). Каждая фаза — отдельный процесс со своим кодом бота в PYTHONPATH.

Поиск id Яндекса у владельца работает без флага: таблица STATIC_CITIES → кэш в памяти → файл кэша → подсказки
Яндекса по сети. На проде файл — state/yandex_ids_cache.json (storage_dir); здесь тот же файл в каталоге проверки
задан через YANDEX_IDS_CACHE, чтобы `get_cache_path` не вызывал `load_settings` (он читает .env). Код поиска id
в `24526ec` и release-4 один и тот же; скрипт следит, что ни одна фаза не идёт в подсказки и не портит файл.

Часть А (каталог <work>/a/state), флаг выключен:
  new  — код этого дерева (release-4) создаёт и заполняет четыре базы;
  old  — код OLD_REF (копия через `git archive`) открывает те же базы, видит записи new, читает и пишет;
  new2 — снова release-4 (выкладка после отката), видит записи old.
  id только из таблицы (MOW, ALA); файл кэша id и avia.sqlite не появляются.

Часть Б (каталог <work>/b/state), в окружении PARTIAL_NOT_FORMAT=1, как в .env после `prod_flag.sh set`.
Перед первой фазой скрипт сам пишет state/yandex_ids_cache.json без сети в формате владельца: {"ROV": "c39"}.
  pnew  — release-4 с флагом: незавершённая выдача yandex — «неполная выдача без офферов» без снимка;
          id ROV — из файла кэша, сеть не вызывается;
  pold  — код OLD_REF (флага не знает) при том же окружении: видит записи pnew, та же выдача — прежний
          «формат выдачи мог измениться» со снимком; файл кэша не трогает (sha256, размер, mtime);
  pnew2 — снова release-4 с флагом: новый текст ошибки снова, записи pold видны.

В каждой фазе — настоящие `Bot._run_search` (цены есть и «все сайты упали»), `Bot._run_deep_search`, `/stats`,
разделы `/admin` (кроме «Телефоны»: он ходит в хаб), прямые вызовы хранилищ, бэкап `backup_all`, `prune`,
`resolve_extra` и `_process_snapshot` для yandex. Поиск и Telegram подменены, HTTP бота — MockTransport с отказом;
вдобавок в процессе фазы транспорты httpx заменены отказом со счётом: ни сети, ни телефонов, ни подсказок Яндекса.
Провал фазы — исключение в шаге, запись лога ERROR и выше или попытка выйти в сеть. Последний шаг — контроль:
поиск падает исключением, и перехват лога обязан увидеть ERROR бота (его записи в провалы не идут).

Запуск интерпретатором с зависимостями бота (requirements.txt), без прокси; каталог --work не должен существовать:
  <venv>/bin/python -B docs/audit/release_4_rollback.py --work <новый каталог>
Контрольные мутации: --old-src <каталог src> — готовый код вместо `git archive OLD_REF`;
--net-probe — каждая фаза ещё спрашивает id KRR (нет ни в таблице, ни в кэше): код владельца идёт в подсказки,
закрытая сеть отказывает — проверка обязана упасть.
Код выхода 0 — обе части без ошибок, базы целы, ожидания выполнены.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import dataclasses
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import time
import traceback
from typing import Any, Callable

OLD_REF_DEFAULT = "24526ec"
REPO = Path(__file__).resolve().parents[2]
ADMIN_ID = 1
PERSON_ID = 555  # живой поиск
DEEP_ID = 556  # глубокий поиск
MARK_USER_BASE = 900  # 900 + номер фазы: человек, которого регистрирует только эта фаза
DAILY_LIMIT = 40
SITES = ("site1", "site2")
DEVICES = ("dev1", "dev2")
GROUPS = ("users", "metrics", "history", "subscriptions")
LEGACY_FILES = tuple(f"{g}.sqlite" for g in GROUPS)
SINGLE_DB = "avia.sqlite"
ADMIN_SECTIONS = ("home", "over", "parse", "health", "ord", "users", "db", "tickets", "subs", "backup")
PHASES = ("new", "old", "new2", "pnew", "pold", "pnew2")
ROWS_EXPECTED = ("searches", "site_runs", "attempts", "price_history", "sub_prices", "notifications")
CONTROL_STEP = "control_error"
DAY_SECONDS = 86400

FLAGS_ON = {"PARTIAL_NOT_FORMAT": "1"}
FLAG_FIELDS = (("partial_not_format", "PARTIAL_NOT_FORMAT"),)
CACHE_FILE = "yandex_ids_cache.json"  # yandex_ids.get_cache_path(): storage_dir / "yandex_ids_cache.json"
CACHE_ENV = "YANDEX_IDS_CACHE"
CACHE_HIT = ("ROV", "c39")  # Ростов-на-Дону; ROV нет в STATIC_CITIES
NET_PROBE = "KRR"  # нет ни в STATIC_CITIES, ни в кэше: код владельца пошёл бы в подсказки
FORMAT_ERROR = "формат выдачи мог измениться"
PARTIAL_ERROR = "неполная выдача без офферов"  # pipeline.PARTIAL_NO_OFFERS_ERROR
YANDEX_TEMPLATE = "https://travel.yandex.ru/avia/search/result/?fromId={origin_id}&toId={destination_id}&when={date_iso}"
YANDEX_API_URL = "https://travel.yandex.ru/api/avia/search/results?qid=rollback&cont=0"
LOADING_TEXT = ("Яндекс Путешествия. Авиабилеты Москва — Алматы. Ищем лучшие цены, подождите. " * 14)[:1024]


def flag_on(var: str) -> bool:
    """Как config.load_settings для PARTIAL_NOT_FORMAT."""
    return os.environ.get(var, "0").strip().lower() in ("1", "true", "yes", "on")


# --- базы и файлы напрямую, мимо кода бота ---


def table_counts(state: Path) -> dict[str, dict[str, int]]:
    """{файл: {таблица: строк}} для четырёх прежних файлов и avia.sqlite, какие есть."""
    out: dict[str, dict[str, int]] = {}
    for name in (*LEGACY_FILES, SINGLE_DB):
        path = state / name
        if not path.is_file():
            continue
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            out[name] = {t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    return out


def by_table(counts: dict[str, dict[str, int]]) -> dict[str, int]:
    """Строк по имени таблицы во всех файлах (имена таблиц в четырёх базах не совпадают)."""
    out: dict[str, int] = {}
    for tables in counts.values():
        for table, n in tables.items():
            out[table] = out.get(table, 0) + n
    return out


def person_counters(state: Path, uid: int) -> list[Any] | None:
    path = state / "users.sqlite"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT search_day, search_count, total_searches FROM users WHERE tg_id = ?",
                         (uid,)).fetchone()
    return list(row) if row else None


def integrity(state: Path) -> dict[str, str]:
    out = {}
    for name in (*LEGACY_FILES, SINGLE_DB):
        path = state / name
        if path.is_file():
            with closing(sqlite3.connect(path)) as db:
                out[name] = str(db.execute("PRAGMA integrity_check").fetchone()[0])
    return out


def file_sig(path: Path) -> dict[str, Any] | None:
    """sha256, размер и mtime файла кэша; None — файла нет."""
    if not path.is_file():
        return None
    st = path.stat()
    return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()[:16], "size": st.st_size,
            "mtime_ns": st.st_mtime_ns}


def write_cache(state: Path) -> Path:
    """state/yandex_ids_cache.json в формате yandex_ids._write_disk_cache_entry владельца, без сети."""
    path = state / CACHE_FILE
    path.write_text(json.dumps({CACHE_HIT[0]: CACHE_HIT[1]}, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# --- фаза: код бота из PYTHONPATH ---


class _Capture(logging.Handler):
    def __init__(self, level: int) -> None:
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _StateLog(logging.Filter):
    """INFO баз, состояния чатов и id yandex — в отчёт фазы (не провал)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name in ("avia.statedb", "avia.chat_state", "avia.yandex_ids")


def _seal_network(attempts: list[str]) -> None:
    """Любой настоящий транспорт httpx в процессе фазы — отказ и запись (прямо и через прокси)."""
    import httpx

    def refuse(request: httpx.Request) -> None:
        attempts.append(f"{request.method} {request.url.copy_with(query=None)}")
        raise httpx.ConnectError("сеть запрещена в проверке отката", request=request)

    def handle(self: Any, request: httpx.Request) -> Any:
        refuse(request)

    async def handle_async(self: Any, request: httpx.Request) -> Any:
        refuse(request)

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async


def _make_results(kind: str, tag: str) -> Callable[[], list[Any]]:
    from avia.models import Offer, SiteResult

    def priced() -> list[Any]:
        return [
            SiteResult(
                name, True,
                [Offer(name, 5000 + 100 * i, airline="TestAir", offer_id=f"{tag}-{name}",
                       depart_time="07:05", arrive_time="10:15", duration="3ч 10м", transfers=0)],
                elapsed=3.0 + i, device=DEVICES[i], fetch_seconds=2.5, priority=0,
            )
            for i, name in enumerate(SITES)
        ]

    def all_down() -> list[Any]:
        return [SiteResult(name, False, [], error="сайт временно недоступен", device=DEVICES[i], priority=0)
                for i, name in enumerate(SITES)]

    return priced if kind == "priced" else all_down


class _FakeSearch:
    """Подмена avia.bot.search: отдаёт готовые результаты или падает error, без телефонов и сети."""

    def __init__(self, make: Callable[[], list[Any]], error: Exception | None = None) -> None:
        self.make = make
        self.error = error

    async def __call__(self, q: Any, s: Any, *, deep: bool = False, **kwargs: Any) -> list[Any]:
        if self.error is not None:
            raise self.error
        return self.make()


def _make_bot(state: Path, debug_dir: Path) -> Any:
    import httpx

    from avia.bot import Bot
    from avia.config import Settings, SiteConfig

    def refuse(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"сеть запрещена в проверке отката: {request.url}")

    class LocalBot(Bot):
        def __init__(self, settings: Any) -> None:
            super().__init__(settings)
            self.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self._next_msg_id = 200

        async def call(self, method: str, **params: Any) -> Any:
            self.calls.append((method, params))
            if method == "sendMessage":
                self._next_msg_id += 1
                return {"message_id": self._next_msg_id, "chat": {"id": params.get("chat_id")}}
            if method in ("answerCallbackQuery", "deleteMessage", "editMessageText"):
                return True
            if method == "getUpdates":
                return []
            return {"ok": True}

        async def send_photo(self, chat_id: int, png_bytes: bytes, *args: Any, **kwargs: Any) -> Any:
            self.calls.append(("sendPhoto", {"chat_id": chat_id, "bytes": len(png_bytes)}))
            return {"message_id": 1}

    # флаг выпуска 4 — из окружения, как load_settings; у OLD_REF такого поля нет
    known = {f.name for f in dataclasses.fields(Settings)}
    flags = {name: flag_on(var) for name, var in FLAG_FIELDS if name in known}
    settings = Settings(
        sites=[SiteConfig(name=name, url_template=f"http://{name}.invalid/{{origin}}") for name in SITES],
        tg_token="t",
        tg_allowed_ids={ADMIN_ID},
        tg_open=True,
        daily_search_limit=DAILY_LIMIT,
        storage_dir=state,
        debug_dir=debug_dir,
        **flags,
    )
    return LocalBot(settings)


def _yandex_site() -> Any:
    from avia.config import SiteConfig

    return SiteConfig(name="yandex_travel", url_template=YANDEX_TEMPLATE, parser="yandex_travel",
                      id_resolver="yandex")


def _markers(state: Path, expect: str, ctx: dict[str, Any]) -> str:
    """Записи фазы expect (метка «<фаза>-…» и её человек) видны этому коду: стор бота и SQL по файлам."""
    bot = ctx["bot"]
    uid = MARK_USER_BASE + PHASES.index(expect)
    found = {"user (UserStore.get)": int(bot.users.get(uid) is not None)}
    queries = (
        ("metrics", "attempts", "search_id = ?", f"{expect}-sid"),
        ("metrics", "price_timeline", "search_id = ?", f"{expect}-sid"),
        ("history", "price_history", "offer_id LIKE ?", f"{expect}-%"),
        ("subscriptions", "sub_prices", "offer_id = ?", f"{expect}-sub"),
        ("subscriptions", "notifications", "offer_id = ?", f"{expect}-sub"),
        ("metrics", "searches", "card_seconds = ?", 6.25 + PHASES.index(expect)),
    )
    for group, table, where, arg in queries:
        with closing(sqlite3.connect(state / f"{group}.sqlite")) as db:
            found[table] = db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (arg,)).fetchone()[0]
    missing = [k for k, n in found.items() if n < 1]
    if missing:
        raise AssertionError(f"записей фазы {expect} не видно: {missing}; найдено {found}")
    return json.dumps(found, ensure_ascii=False)


def _yandex_steps(phase: str, ctx: dict[str, Any], attempts: list[str],
                  net_probe: bool) -> list[tuple[str, Callable[[], Any]]]:
    """Шаги yandex: id городов (таблица и файл кэша), снимок незавершённой выдачи, строка с новым текстом ошибки."""
    from datetime import date

    from avia.models import Query

    day = date(2026, 12, 10)
    cached = phase.startswith("p")  # часть Б: файл кэша записан скриптом

    async def ids() -> str:
        from avia import yandex_ids
        from avia.pipeline import resolve_extra
        from avia.sites import build_url

        path = yandex_ids.get_cache_path()
        if path != Path(os.environ[CACHE_ENV]):
            raise AssertionError(f"код читает кэш id не там: {path}")
        site = _yandex_site()
        base = await resolve_extra(site, Query(origin="MOW", destination="ALA", depart=day))
        if base != {"origin_id": "c213", "destination_id": "c22177"}:
            raise AssertionError(f"MOW→ALA из таблицы: {base}")
        detail = f"MOW→ALA {base['origin_id']}/{base['destination_id']} из таблицы"
        if cached:
            q = Query(origin=CACHE_HIT[0], destination="MOW", depart=day)
            extra = await resolve_extra(site, q)
            if extra["origin_id"] != CACHE_HIT[1]:
                raise AssertionError(f"{CACHE_HIT[0]} из файла кэша: {extra}; сеть {attempts}")
            url = build_url(site, q, extra=extra).split("?", 1)[1]
            detail += f", {CACHE_HIT[0]} {extra['origin_id']} из {path.name} (url {url})"
        if net_probe:  # мутация: id, которого нет нигде, — код владельца идёт в подсказки
            await resolve_extra(site, Query(origin=NET_PROBE, destination="MOW", depart=day))
        return f"{detail}, сеть {len(attempts)}"

    async def partial_snapshot() -> str:
        from avia.collector import Snapshot
        from avia.pipeline import _process_snapshot

        s = ctx["bot"].s
        flag = bool(getattr(s, "partial_not_format", False))
        chunk = json.dumps({"reference": {"flights": [], "companies": [], "aviaCompanies": [], "companyTariffs": [],
                                          "stations": []},
                            "variants": {"fares": []}, "cont": 1, "progress": {"current": 6, "all": 20},
                            "status": "ok"})
        snap = Snapshot(url="https://travel.yandex.ru/avia/search/result/?fromId=c213&toId=c22177",
                        text=LOADING_TEXT, json_payloads=[(YANDEX_API_URL, chunk)])
        before = len(list(s.debug_dir.iterdir())) if s.debug_dir.exists() else 0
        try:
            await _process_snapshot(_yandex_site(), snap, Query(origin="MOW", destination="ALA", depart=day), s)
            raise AssertionError("незавершённая выдача без офферов прошла без ошибки")
        except Exception as exc:  # ParserEmptyError у обоих кодов
            error = str(exc)
        after = len(list(s.debug_dir.iterdir())) if s.debug_dir.exists() else 0
        want_text, want_files = (PARTIAL_ERROR, 0) if flag else (FORMAT_ERROR, 1)
        if want_text not in error or after - before != want_files:
            raise AssertionError(f"partial_not_format={flag}: «{error}», снимков +{after - before}")
        return f"partial_not_format={flag}: «{error}», снимков в debug +{after - before}"

    def partial_row() -> str:
        from avia.models import SiteResult

        res = [SiteResult("yandex_travel", False, [], error=PARTIAL_ERROR, device=DEVICES[0], priority=0)]
        ctx["bot"].metrics.record_results("user", res, priority=0)
        return f"site_runs.error = «{PARTIAL_ERROR}» записана"

    def partial_rows_seen() -> str:
        rows = ctx["bot"].metrics.recent_errors(limit=50, since_ts=0)
        seen = sum(1 for r in rows if PARTIAL_ERROR in json.dumps(r, ensure_ascii=False, default=str))
        if seen < 1:
            raise AssertionError(f"recent_errors не показывает «{PARTIAL_ERROR}»: {rows[:3]}")
        return f"recent_errors: строк с «{PARTIAL_ERROR}» {seen}"

    steps: list[tuple[str, Callable[[], Any]]] = [("yandex_ids", ids), ("yandex_partial_snapshot", partial_snapshot)]
    if phase == "pnew":
        steps.append(("partial_row", partial_row))
    if phase in ("pold", "pnew2"):
        steps.append(("partial_rows_seen", partial_rows_seen))
    return steps


def _steps(phase: str, state: Path, work: Path, expect: str | None, attempts: list[str],
           net_probe: bool) -> tuple[list[tuple[str, Callable[[], Any]]], dict]:
    """Шаги фазы по порядку — (имя, функция или корутина) — и ctx, где после первого шага лежит бот."""
    from datetime import date

    import avia.bot as bot_mod
    from avia.backup import backup_all, list_backups
    from avia.criteria import SearchCriteria
    from avia.dialog import DeepSearchRequest, SearchRequest, Session, Step
    from avia.models import Query
    from avia.speed import get_speed_table, reset_speed_tables

    query = Query(origin="MOW", destination="ALA", depart=date(2026, 12, 10))
    ctx: dict[str, Any] = {}
    now = time.time()
    since = now - 7 * DAY_SECONDS
    mark_user = MARK_USER_BASE + PHASES.index(phase)

    def make() -> str:
        ctx["bot"] = _make_bot(state, work / f"debug_{phase}")
        for uid in (ADMIN_ID, PERSON_ID, DEEP_ID, mark_user):
            ctx["bot"].users.register(uid, None, "Имя")
        flags = {name: getattr(ctx["bot"].s, name) for name, _var in FLAG_FIELDS if hasattr(ctx["bot"].s, name)}
        return f"metrics={'on' if ctx['bot'].metrics is not None else 'off'} флаг выпуска 4: {flags or 'нет поля'}"

    def live(kind: str) -> Callable[[], Any]:
        async def run() -> str:
            bot = ctx["bot"]
            bot_mod.search = _FakeSearch(_make_results(kind, f"{phase}-live-{kind}"))
            bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id=f"{phase}-{kind}")
            await bot._run_search(PERSON_ID, SearchRequest(query=query))
            return f"step={bot.dialog.sessions[PERSON_ID].step.name}"
        return run

    async def deep() -> str:
        bot = ctx["bot"]
        make_results = _make_results("priced", f"{phase}-deep")
        bot_mod.search = _FakeSearch(make_results)
        res = make_results()
        bot.store.put(DEEP_ID, query, res, "any", [o for r in res for o in r.offers])
        bot.dialog.sessions[DEEP_ID] = Session(step=Step.DONE, dialog_id=f"{phase}-deep")
        await bot._run_deep_search(DEEP_ID, DeepSearchRequest(query=query))
        return "ok"

    async def stats() -> str:
        await ctx["bot"]._admin_command(ADMIN_ID, "/stats")
        return "ok"

    async def admin() -> str:
        done = []
        for section in ADMIN_SECTIONS:
            text, _markup = await ctx["bot"]._render_admin_panel(section)
            done.append(f"{section}:{len(text)}")
        return " ".join(done)

    def metrics_rw() -> str:
        m = ctx["bot"].metrics
        res = _make_results("priced", f"{phase}-direct")()
        m.record_results("bg", res, priority=1)
        m.record_attempt(site=SITES[0], device=DEVICES[0], source="user", role="primary", outcome="ok",
                         offers=1, fetch_seconds=2.5, queue_wait=0.1, search_id=f"{phase}-sid",
                         stop_reason="quiet", t_first_offer=1.0, t_last_improve=2.0)
        m.record_attempt(site=SITES[1], device=DEVICES[1], source="user", role="retry", outcome="captcha")
        # card_seconds = 6.25 + номер фазы — метка строки searches этой фазы
        m.record_search("user", 12.0, res, card_seconds=6.25 + PHASES.index(phase), card_sites_ok=2,
                        card_min_price=5000.0, full_min_price=5000.0, preview_seconds=1.2, preview_min_price=4900.0)
        m.record_timeline(search_id=f"{phase}-sid", site=SITES[0], device=DEVICES[0], woke=True,
                          t_first_match=1.0, t_last=2.0, final_min=5000, points=[{"t": 1.0, "min": 5000}])
        m.set_watch_state(SITES[0], "ok", now, "ok")
        return json.dumps({
            "summary": len(m.summary(since)), "by_device": len(m.summary_by_device(since)),
            "by_site_device": len(m.summary_by_site_device(since)),
            "recent_errors": len(m.recent_errors(limit=10, since_ts=since)),
            "counts_by_source": m.counts_by_source(since), "timelines": len(m.timelines(since_ts=since)),
            "watch_stats": len(m.watch_stats(since)), "watch_state": bool(m.get_watch_state(SITES[0])),
            "site_recent_outcomes": len(m.site_recent_outcomes(SITES[0], since)),
        }, ensure_ascii=False)

    def speed() -> str:
        reset_speed_tables()
        table = get_speed_table(ctx["bot"].s)
        table.refresh()
        order = table.order_candidates(ctx["bot"].s.sites[0], list(DEVICES), priority=0)
        status = table.get_pair_status(SITES[0], DEVICES[0])
        return f"order={list(order)} status={type(status).__name__} db={Path(table.metrics_path).name}"

    def users() -> str:
        u = ctx["bot"].users
        return json.dumps({"count": u.count(), "stats": u.stats(), "recent": len(u.recent()),
                           "top": len(u.top_searchers()), "active_7d": u.count_active_since(since),
                           "new_7d": u.count_since_created(since)}, ensure_ascii=False)

    def subs() -> str:
        s = ctx["bot"].subs
        sub = s.create(PERSON_ID, query, "any", SearchCriteria(), now=now)
        s.record_price(sub.id, 5000, "RUB", f"{phase}-sub", now)
        s.record_notification(sub.id, f"{phase}-sub", 5000, ["drop"], now)
        s.mark_checked(sub.id, now)
        today = date.fromtimestamp(now)
        return json.dumps({"sub_id": sub.id, "active": len(s.list_active(PERSON_ID)), "due": len(s.due(now, today)),
                           "prices": len(s.recent_prices(sub.id, 0)), "first": s.first_price(sub.id),
                           "reasons": s.notification_reason_counts(0), "tables": s.table_stats()},
                          ensure_ascii=False, default=str)

    def history() -> str:
        h = ctx["bot"].history
        return json.dumps({"tables": h.table_stats(), "searches": h.count_searches_since(0),
                           "rows": h.rows_since(0), "route_stats": h.route_stats(query) is not None},
                          ensure_ascii=False, default=str)

    def backup() -> str:
        dest = work / f"backups_{phase}"
        made = backup_all(state, dest, now=now)
        return f"{len(made)} files: {sorted(p.name.split('-')[0] for p in made)}, listed {len(list_backups(dest))}"

    def prune() -> str:
        return f"metrics={ctx['bot'].metrics.prune(keep_days=90)} history={ctx['bot'].history.prune(keep_days=45)}"

    async def control_error() -> str:
        """Контроль перехвата лога: поиск падает, бот пишет log.exception("search failed")."""
        bot = ctx["bot"]
        bot_mod.search = _FakeSearch(_make_results("priced", f"{phase}-control"),
                                     error=RuntimeError("контроль перехвата лога"))
        bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id=f"{phase}-control")
        await bot._run_search(PERSON_ID, SearchRequest(query=query))
        return f"step={bot.dialog.sessions[PERSON_ID].step.name}"

    steps: list[tuple[str, Callable[[], Any]]] = [("bot", make)]
    if expect:  # сначала — видны ли чужие записи, до своих
        steps.append((f"markers_{expect}", lambda: _markers(state, expect, ctx)))
    steps += [
        ("live_priced", live("priced")), ("live_all_down", live("all_down")), ("deep", deep),
        ("stats", stats), ("admin", admin), ("metrics", metrics_rw), ("speed", speed), ("users", users),
        ("subscriptions", subs), ("history", history),
        *_yandex_steps(phase, ctx, attempts, net_probe),
        ("backup", backup), ("prune", prune),
        (CONTROL_STEP, control_error),
    ]
    return steps, ctx


async def _run_steps(steps: list[tuple[str, Callable[[], Any]]], report: dict[str, Any], capture: _Capture) -> None:
    """Все шаги в одном цикле событий: объекты бота не переходят между циклами."""
    for name, fn in steps:
        t0 = time.perf_counter()
        first_record = len(capture.records)
        try:
            detail = fn()
            if inspect.isawaitable(detail):
                detail = await detail
            report["steps"].append({"step": name, "ok": True, "detail": detail,
                                    "seconds": round(time.perf_counter() - t0, 2)})
        except Exception as exc:  # шаг упал — фаза провалена, остальные шаги всё равно идут
            report["steps"].append({"step": name, "ok": False, "error": repr(exc),
                                    "traceback": traceback.format_exc(limit=6)})
            report["failed_steps"].append(name)
            if name == "bot":
                return
        finally:
            if name == CONTROL_STEP:
                report["control_records"] = [first_record, len(capture.records)]


def run_phase(phase: str, state: Path, work: Path, expect: str | None, net_probe: bool) -> dict[str, Any]:
    attempts: list[str] = []
    _seal_network(attempts)
    capture = _Capture(logging.WARNING)
    state_log = _Capture(logging.INFO)
    state_log.addFilter(_StateLog())
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(capture)
    root.addHandler(state_log)
    import avia

    report: dict[str, Any] = {
        "phase": phase, "avia": str(Path(avia.__file__).resolve().parent),
        "flags_env": {var: os.environ.get(var, "") for _name, var in FLAG_FIELDS},
        "id_cache": os.environ.get(CACHE_ENV, ""),
        "before": table_counts(state), "person_before": person_counters(state, PERSON_ID),
        "steps": [], "failed_steps": [],
    }
    steps, ctx = _steps(phase, state, work, expect, attempts, net_probe)
    asyncio.run(_run_steps(steps, report, capture))
    try:
        from avia.metrics import wait_metrics_io
        wait_metrics_io(10.0)
    except ImportError:
        pass
    lo, hi = report.get("control_records", [0, 0])
    report.update({
        "after": table_counts(state), "person_after": person_counters(state, PERSON_ID),
        "network_attempts": attempts,
        "log": [{"level": r.levelname, "logger": r.name, "msg": r.getMessage()[:300]} for r in capture.records],
        "state_log": [f"{r.name}: {r.getMessage()[:300]}" for r in state_log.records],
        "errors": sum(1 for i, r in enumerate(capture.records) if r.levelno >= logging.ERROR and not lo <= i < hi),
        "control_caught": [f"{r.levelname} {r.name}: {r.getMessage()[:80]}" for r in capture.records[lo:hi]
                           if r.levelno >= logging.ERROR],
    })
    return report


# --- оркестратор ---


def _git_archive(ref: str, dest: Path, paths: tuple[str, ...] = ()) -> Path:
    archive = dest.with_suffix(".tar")
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "-o", str(archive), ref, *paths], check=True)
    dest.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")
    return dest


def _env(src: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Чистое окружение: без прокси, токенов и флагов из оболочки; .pyc не пишем."""
    keep = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    return {**keep, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
            **(extra or {})}


def _phase(phase: str, src: Path, state: Path, work: Path, extra: dict[str, str],
           expect: str | None = None, net_probe: bool = False) -> dict[str, Any]:
    cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "--phase", phase,
           "--state", str(state), "--work", str(work)]
    if expect:
        cmd += ["--expect", expect]
    if net_probe:
        cmd.append("--net-probe")
    proc = subprocess.run(cmd, cwd=work, env=_env(src, extra), capture_output=True, text=True)
    (work / f"phase_{phase}.stderr").write_text(proc.stderr)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"фаза {phase}: процесс упал, код {proc.returncode}\n{proc.stderr[-3000:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _delta(before: dict[str, dict[str, int]], after: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for name, tables in after.items():
        prev = before.get(name, {})
        changed = {t: n - prev.get(t, 0) for t, n in tables.items() if n != prev.get(t, 0)}
        if changed:
            out[name] = changed
    return out


def _phase_problems(rep: dict[str, Any]) -> list[str]:
    phase = rep["phase"]
    problems = []
    if rep["failed_steps"]:
        problems.append(f"{phase}: упали шаги {rep['failed_steps']}")
    if rep["errors"]:
        problems.append(f"{phase}: в логе {rep['errors']} записей ERROR")
    if not rep["control_caught"]:
        problems.append(f"{phase}: контроль не сработал — перехват лога не видит ERROR бота")
    if rep["network_attempts"]:
        problems.append(f"{phase}: попытки выйти в сеть {rep['network_attempts']}")
    before, after = by_table(rep["before"]), by_table(rep["after"])
    for table in ROWS_EXPECTED:
        if after.get(table, 0) <= before.get(table, 0):
            problems.append(f"{phase}: в {table} не добавилось строк")
    return problems


def _print_phase(rep: dict[str, Any]) -> None:
    flags = " ".join(f"{k}={v}" for k, v in rep["flags_env"].items() if v)
    print(f"== фаза {rep['phase']}: код {rep['avia']}" + (f" ({flags})" if flags else " (флаги выключены)"))
    for st in rep["steps"]:
        print(f"  {'ok ' if st['ok'] else 'ERR'} {st['step']}: {st.get('detail') or st.get('error')}")
    print(f"  строки (добавлено): {json.dumps(_delta(rep['before'], rep['after']), ensure_ascii=False)}")
    print(f"  попытки человека {PERSON_ID} (день, за день, всего): {rep['person_before']} → {rep['person_after']}")
    levels: dict[str, int] = {}
    for rec in rep["log"]:
        key = f"{rec['level']} {rec['logger']}"
        levels[key] = levels.get(key, 0) + 1
    print(f"  лог WARNING+: {json.dumps(levels, ensure_ascii=False)}; ERROR вне контроля: {rep['errors']}")
    print(f"  контроль (поиск падает исключением): {rep['control_caught']}")
    print(f"  попытки выйти в сеть (транспорт httpx): {len(rep['network_attempts'])} {rep['network_attempts']}")
    for rec in rep["log"]:
        if rec["level"] in ("ERROR", "CRITICAL"):
            print(f"    {rec['level']} {rec['logger']}: {rec['msg']}")
    for line in rep["state_log"]:
        print(f"  лог: {line}")


def _run(phases: tuple[tuple[str, Path, str | None], ...], state: Path, base: Path,
         extra: dict[str, str], cache: Path, net_probe: bool) -> list[str]:
    """Фазы по очереди; после каждой — файл кэша id тот же (или его по-прежнему нет)."""
    problems: list[str] = []
    for phase, src, expect in phases:
        sig_before = file_sig(cache)
        rep = _phase(phase, src, state, base, extra=extra, expect=expect, net_probe=net_probe)
        _print_phase(rep)
        problems += _phase_problems(rep)
        sig_after = file_sig(cache)
        same = sig_after == sig_before
        print(f"  {CACHE_FILE}: {'не изменился' if same else 'ИЗМЕНИЛСЯ'} {json.dumps(sig_after)}")
        if not same:
            problems.append(f"{phase}: {CACHE_FILE} изменился: {sig_before} → {sig_after}")
    return problems


def _finish(label: str, state: Path, problems: list[str]) -> list[str]:
    if (state / SINGLE_DB).exists():
        problems.append(f"часть {label}: появилась {SINGLE_DB} без DB_SINGLE")
    print(f"== state/ после части {label}: {', '.join(sorted(p.name for p in state.iterdir()))}")
    checks = integrity(state)
    print(f"== integrity_check: {json.dumps(checks)}")
    return problems + [f"{label}: integrity {db}: {res}" for db, res in checks.items() if res != "ok"]


def part_a(work: Path, old_src: Path, net_probe: bool) -> list[str]:
    print("######## часть А: release-4 → OLD_REF → release-4, PARTIAL_NOT_FORMAT выключен")
    base = work / "a"
    state = base / "state"
    state.mkdir(parents=True)
    cache = state / CACHE_FILE
    phases = (("new", REPO / "src", None), ("old", old_src, "new"), ("new2", REPO / "src", "old"))
    problems = _run(phases, state, base, extra={CACHE_ENV: str(cache)}, cache=cache, net_probe=net_probe)
    if cache.exists():
        problems.append(f"часть А: появился {CACHE_FILE} — кто-то ходил за id в подсказки")
    return _finish("А", state, problems)


def part_b(work: Path, old_src: Path, net_probe: bool) -> list[str]:
    print(f"######## часть Б: PARTIAL_NOT_FORMAT=1, готовый state/{CACHE_FILE} → OLD_REF → release-4")
    base = work / "b"
    state = base / "state"
    state.mkdir(parents=True)
    cache = write_cache(state)
    print(f"  {CACHE_FILE} записан скриптом: {cache.read_text(encoding='utf-8')!r} {json.dumps(file_sig(cache))}")
    phases = (("pnew", REPO / "src", None), ("pold", old_src, "pnew"), ("pnew2", REPO / "src", "pold"))
    problems = _run(phases, state, base, extra={**FLAGS_ON, CACHE_ENV: str(cache)}, cache=cache, net_probe=net_probe)
    return _finish("Б", state, problems)


def orchestrate(work: Path, old_ref: str, old_src: Path | None, net_probe: bool) -> int:
    work = work.resolve()
    work.mkdir(parents=True)  # нет каталога — создаём; есть — ошибка: чужое не трогаем
    if old_src:
        old = old_src.resolve()
    else:
        old = _git_archive(old_ref, work / f"old_{old_ref}") / "src"
    print(f"OLD_REF {old_ref}: {old}" + (" (МУТАЦИЯ --net-probe: каждая фаза спрашивает id KRR)" if net_probe else ""))
    problems: list[str] = []
    for part in (lambda: part_a(work, old, net_probe), lambda: part_b(work, old, net_probe)):
        try:
            problems += part()
        except RuntimeError as exc:
            problems.append(str(exc))
    print("== итог: " + ("OK" if not problems else "ПРОВАЛ\n  " + "\n  ".join(problems)))
    return 0 if not problems else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--work", type=Path, required=True, help="новый каталог для баз и копий кода")
    ap.add_argument("--old-ref", default=OLD_REF_DEFAULT, help="код отката (по умолчанию 24526ec, прод)")
    ap.add_argument("--old-src", type=Path, help="готовый каталог src вместо git archive (контрольная мутация)")
    ap.add_argument("--net-probe", action="store_true",
                    help="контрольная мутация: каждая фаза спрашивает id KRR — код владельца пойдёт в закрытую сеть")
    ap.add_argument("--phase", choices=PHASES, help=argparse.SUPPRESS)
    ap.add_argument("--state", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--expect", choices=PHASES, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.phase:
        report = run_phase(args.phase, args.state.resolve(), args.work.resolve(), args.expect, args.net_probe)
        print(json.dumps(report, ensure_ascii=False, default=str))
        return 0
    return orchestrate(args.work, args.old_ref, args.old_src, args.net_probe)


if __name__ == "__main__":
    sys.exit(main())
