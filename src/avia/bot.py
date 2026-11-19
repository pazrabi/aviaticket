"""Telegram-бот на long polling (только httpx, без лишних зависимостей)."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import date, datetime
from html import escape
import inspect
import json
import logging
import math
import secrets
from pathlib import Path
import shutil
import time
from typing import Any
import uuid

import httpx

from . import admin_panel, advice, analytics, charts, forecast
from .backup import backup_all, list_backups
from .bg_collector import BackgroundCollector
from .card_early import (
    CompactView,
    EarlyCard,
    SiteWatch,
    card_metrics,
    live_site_names,
    min_price,
    sites_with_prices,
)
from .chat_state import open_chat_state
from .config import Settings, load_settings
from .deep_cache import DeepCache
from .fresh_cache import FreshCache
from .dialog import (
    HELP,
    DeepSearchRequest,
    Dialog,
    HistoryRequest,
    Reply,
    SearchRequest,
    Session,
    Step,
    compact_keyboard,
    full_keyboard,
    to_reply_markup,
)
from .filters import apply_criteria
from .formatting import (
    build_compact_report,
    build_report,
    date_ru,
    format_details,
    is_unavailable,
    money,
)
from .guard import friendly_error
from .history import PriceHistory
from .metrics import MetricsStore
from .models import Query, SiteResult
from .offers import assign_ids, filter_by_baggage
from .parsing import city_name
from .phones import PhoneRegistry
from .pipeline import search
from .scheduler import Scheduler
from .statedb import db_path, db_single_enabled
from .store import ResultStore
from .subscriptions import NotifyRules, SubscriptionStore
from .tg_text import html_to_plain, split_html
from .tp_preview import missing_token, preview_enabled, preview_metrics, run_preview, stop_preview
from .sub_prefilter import SubPrefilter
from .sub_prefilter import missing_token as sub_prefilter_missing_token
from .sub_prefilter import prefilter_enabled as sub_prefilter_enabled
from .users import UserStore

log = logging.getLogger("avia.bot")
API = "https://api.telegram.org/bot{token}/{method}"
# 429 от Telegram: повторяем после retry_after, но не дольше минуты на попытку и не больше 3 раз
TG_MAX_RETRIES = 3
TG_MAX_RETRY_AFTER = 60.0
# ответ на нажатие кнопки не повторяем: пауза задержала бы само действие, а старый запрос Telegram всё равно отвергнет
TG_NO_RETRY_METHODS = frozenset({"answerCallbackQuery"})


def _retry_after(data: dict) -> float | None:
    """Пауза из ответа 429 (не дольше TG_MAX_RETRY_AFTER); None — ответ не 429 или без retry_after."""
    if data.get("error_code") != 429:
        return None
    value = (data.get("parameters") or {}).get("retry_after")
    try:
        return min(max(float(value), 0.0), TG_MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        return None


SEARCH_BUDGET_WINDOW_SECONDS = 3600.0  # окно бюджета поисков на бота (SEARCH_BUDGET_PER_HOUR)
NEW_PEOPLE_FULL_TEXT = (
    "🙏 Сегодня бот уже принял всех новых людей, сколько может. Загляните завтра, будем рады помочь."
)


def _local_day_start(ts: float) -> float:
    """Начало местных суток, в которые попадает ts (как search_day в users.try_use_search)."""
    return datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


async def _search_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Вызывает search с priority и on_site_done, а при несовместимости мока (TypeError) повторяет без них."""
    samples_dir = kwargs.pop("samples_dir", None)
    from .samples import sample_capture_context
    with sample_capture_context(samples_dir):
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if not has_var_kw:
                kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
        except (ValueError, TypeError):
            pass
        try:
            return await fn(*args, **kwargs)
        except TypeError as e:
            if "unexpected keyword argument" not in str(e):
                raise
            kwargs.pop("on_site_done", None)
            kwargs.pop("priority", None)
            kwargs.pop("deep", None)
            kwargs.pop("fresh_cache", None)
            kwargs.pop("fresh_max_age", None)
            return await fn(*args, **kwargs)


class WaitMessageUpdater:
    """Обновляет сообщение ожидания по мере готовности отдельных сайтов (с ограничением частоты)."""

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int | None,
        sites: list[Any],
        header: str,
        footer: str,
        min_interval: float = 1.5,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.sites = sites
        self.header = header
        self.footer = footer
        self.min_interval = min_interval
        self.site_status: dict[str, str] = {s.name: f"⏳ {escape(s.name)}" for s in sites}
        self.results_by_site: dict[str, SiteResult] = {}
        self.preview_line: str | None = None  # П32: строка кэша Aviasales под шапкой; None — строки нет
        self.last_edit_time: float = float("-inf")
        self.last_rendered_text: str = self._render()
        self.closed: bool = False
        self._lock = asyncio.Lock()

    def _render(self) -> str:
        lines = [self.header]
        if self.preview_line:
            lines.append(self.preview_line)
        lines.append("")
        if self.site_status:
            ordered = sorted(self.sites, key=lambda s: self.site_status.get(s.name, "").startswith("💤"))
            for s in ordered:
                st = self.site_status.get(s.name, f"⏳ {escape(s.name)}")
                lines.append(st)
            for name, st in self.site_status.items():
                if not any(s.name == name for s in self.sites):
                    lines.append(st)
            lines.append("")
        lines.append(self.footer)
        return "\n".join(lines)

    async def on_site_done(self, res: SiteResult) -> None:
        async with self._lock:
            self.results_by_site[res.site] = res
            if res.ok and res.offers:
                min_offer = min(res.offers, key=lambda o: o.price)
                self.site_status[res.site] = f"✅ {escape(res.site)} · от {money(min_offer.price, min_offer.currency)}"
            elif is_unavailable(res):
                self.site_status[res.site] = f"💤 {escape(res.site)} · пока недоступен"
            else:
                err = res.error or "не ответил"
                self.site_status[res.site] = f"⚠️ {escape(res.site)} · {escape(err)}"

            if not self.closed:
                now = time.monotonic()
                if self.last_edit_time == float("-inf") or (now - self.last_edit_time >= self.min_interval):
                    await self._push_edit(now)

    async def show_preview(self, line: str) -> bool:
        """П32: строка кэша под шапкой, правка сразу; True — сообщение ожидания её показывает.

        Правка не прошла или задачу сняли посреди правки (конец поиска) — строку не держим: иначе она всплывёт
        с правкой сайта или с последней правкой ожидания, а метрика скажет «не было».
        """
        async with self._lock:
            if self.closed or self.message_id is None:
                return False
            self.preview_line = line
            shown = False
            try:
                await self._push_edit(time.monotonic(), force=True)
                shown = self.last_rendered_text == self._render()
            finally:
                if not shown:
                    self.preview_line = None
            return shown

    async def flush(self) -> None:
        async with self._lock:
            now = time.monotonic()
            await self._push_edit(now, force=True)
            self.closed = True

    async def _push_edit(self, now: float, force: bool = False) -> None:
        if self.message_id is None:
            return
        text = self._render()
        if text == self.last_rendered_text:
            return
        if not force and self.last_edit_time != float("-inf") and (now - self.last_edit_time < self.min_interval):
            return
        self.last_edit_time = now
        try:
            # без повторов на 429: правка косметическая, а пауза держала бы on_site_done и весь поиск
            await self.bot.call(
                "editMessageText",
                retries=0,
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                parse_mode="HTML",
            )
            self.last_rendered_text = text
        except Exception as e:
            err_str = str(e).lower()
            if "not modified" not in err_str:
                log.warning("Сбой editMessageText сообщения ожидания: %s", e)


HISTORY_CHART_MIN_POINTS = 4
HISTORY_CHART_MIN_SPAN_SECONDS = 12 * 3600.0


def _history_is_enough(series: list[tuple[float, int]] | None) -> bool:
    """Достаточно ли замеров для осмысленного графика: не меньше 4 точек и разброс по времени от 12 часов."""
    try:
        if not series or len(series) < HISTORY_CHART_MIN_POINTS:
            return False
        times = [float(t) for t, _ in series]
        return (max(times) - min(times)) >= HISTORY_CHART_MIN_SPAN_SECONDS
    except Exception:
        return False


TECH_FAILURE_USER_MESSAGE = (
    "К сожалению, поиск сейчас недоступен по техническим причинам. "
    "Приносим извинения за неудобства. Попробуйте позже."
)


def is_unsupported_error(error: str | None) -> bool:
    """True, если сайт отклонил поиск из-за неподдерживаемого направления/аэропорта/типа билета."""
    if not error:
        return False
    err_low = error.lower()
    return (
        "не ищет по отдельному аэропорту" in err_low
        or "обратные билеты пока не поддерживаются" in err_low
        or "пока не поддерживается" in err_low
    )


def is_total_technical_failure(results: Sequence[SiteResult]) -> bool:
    """True, если ни один поддерживаемый сервис не смог быть проверен из-за техошибок.

    Не путать с:
    - успешным поиском без билетов (any(r.ok) == True, но билетов нет);
    - фильтрами (билеты были, но скрыты фильтрами человека);
    - неподдерживаемыми аэропортами/маршрутами (все сайты вернули ошибку несовместимости направления).
    """
    if not results:
        return True
    if any(r.ok for r in results):
        return False
    supported = [r for r in results if not is_unsupported_error(r.error)]
    if not supported:
        return False
    return True


def classify_site_error_type(r: SiteResult) -> str:
    """Классифицирует ошибку сайта в стандартизованный тип ошибки без утечки секретов и персональных данных."""
    if r.captcha:
        return "captcha"
    err = (r.error or "").lower()
    if not err:
        return "unknown_error"
    if "502" in err:
        return "http_502"
    if "503" in err:
        return "http_503"
    if "504" in err:
        return "http_504"
    if "таймаут" in err or "timeout" in err:
        return "timeout"
    if "нет сети" in err or "transport" in err or "connection" in err:
        return "network_error"
    if "капч" in err or "блокировк" in err:
        return "captcha"
    if "недоступен" in err:
        return "unavailable"
    if "0 вариантов" in err or "empty" in err or "неполная выдача" in err:
        return "empty_result"
    if "не ищет по отдельному аэропорту" in err:
        return "unsupported_airport"
    if "обратные билеты пока не поддерживаются" in err:
        return "unsupported_roundtrip"
    if "пока не поддерживается" in err:
        return "unsupported_destination"
    return "technical_error"


def log_total_technical_failure(
    search_id: str,
    q: Query,
    results: Sequence[SiteResult],
    source: str,
    settings: Any = None,
) -> dict[str, Any]:
    """Формирует структурированный лог полного технического отказа без токенов, URL с секретами и ПДн."""
    sites_sources: dict[str, str] = {}
    if settings and hasattr(settings, "sites"):
        sites_sources = {s.name: getattr(s, "source", "browser") for s in settings.sites}

    site_errors = {}
    for r in results:
        site_errors[r.site] = {
            "error_type": classify_site_error_type(r),
            "source": sites_sources.get(r.site, getattr(r, "source", "unknown")),
        }

    log_data = {
        "event": "total_search_technical_failure",
        "search_id": search_id,
        "route": f"{q.origin}-{q.destination}",
        "origin": q.origin,
        "destination": q.destination,
        "depart": q.depart.isoformat(),
        "return_date": q.return_date.isoformat() if q.return_date else None,
        "source": source,
        "site_errors": site_errors,
    }
    log.warning("Полный технический отказ пользовательского поиска: %s", json.dumps(log_data, ensure_ascii=False))
    return log_data


class Bot:
    def __init__(
        self,
        settings: Settings,
        store: ResultStore | None = None,
        dialog: Dialog | None = None,
    ):
        if not settings.tg_token:
            raise SystemExit("Задайте TG_BOT_TOKEN в .env")
        if not settings.tg_allowed_ids and not settings.tg_open:
            raise SystemExit("Задайте TG_ALLOWED_IDS в .env (ваш Telegram id) или TG_OPEN=1, иначе некому отвечать")
        self.s = settings
        self.started_at: float = time.time()
        self.http = httpx.AsyncClient(timeout=70)
        self._sleep = asyncio.sleep
        self.busy: set[int] = set()
        self._budget_times: list[float] = []  # старты поисков людей за последний час (SEARCH_BUDGET_PER_HOUR)
        self._known_users: set[int] = set()  # id, которые точно есть в users: лимит новых людей их не ищет
        self._new_day_start: float | None = None  # местные сутки счётчика новых людей (NEW_USERS_PER_DAY)
        self._new_day_count: int = 0  # новых людей за эти сутки
        self.users = UserStore(db_path(settings.storage_dir, "users"))
        if getattr(settings, "phones", None) is not None:
            self.phones = settings.phones
        else:
            self.phones = PhoneRegistry(
                storage_dir=settings.storage_dir,
                phones_new_policy=getattr(settings, "phones_new_policy", "check"),
                phones_snapshot_ttl_seconds=getattr(settings, "phones_snapshot_ttl_seconds", 180),
                phones_hold=getattr(settings, "phones_hold", None),
            )
            self.s.phones = self.phones
        self._phones_fail_count: int = 0
        self._phones_task: asyncio.Task | None = None
        try:
            self.metrics: MetricsStore | None = MetricsStore(db_path(settings.storage_dir, "metrics"))
        except Exception:
            log.exception("метрики недоступны")
            self.metrics = None
        self.last_backup_at: float | None = self._find_last_backup_time()
        self._last_forecast_train: float = 0.0
        self._bg_sem = asyncio.Semaphore(settings.max_parallel_searches)
        self._active_searches: int = 0
        self.history = PriceHistory(db_path(settings.storage_dir, "history"))
        self.bg_collector: BackgroundCollector | None = None
        if self.s.bg_collect:
            self.bg_collector = BackgroundCollector(
                history=self.history,
                search_fn=self._bg_search,
                is_idle=self._is_idle,
                settings=self.s,
            )
        self._bg_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._hist_times: dict[int, float] = {}
        self.chat_state = None  # DB_SINGLE=1: сессии и выдачи в avia.sqlite (chat_state.py), иначе в памяти
        if dialog is not None:
            self.dialog = dialog
            self.store = store if store is not None else dialog.store
            self.subs = dialog.subs
        else:
            self.subs = SubscriptionStore(db_path(settings.storage_dir, "subscriptions"))
            if store is None and db_single_enabled():
                self.chat_state, self.store, sessions = open_chat_state(settings.storage_dir, self._save_chat_state)
                self.dialog = Dialog(sessions=sessions, store=self.store, subs=self.subs)
            else:
                self.store = store if store is not None else ResultStore()
                self.dialog = Dialog(store=self.store, subs=self.subs)
        self.deep_cache = DeepCache(ttl_seconds=getattr(settings, "deep_cache_ttl_seconds", 900))
        try:
            self.fresh_cache = FreshCache()
        except Exception as e:
            log.warning("Ошибка инициализации FreshCache: %s", e)
            self.fresh_cache = None
        self._backup_in_progress: bool = False
        self._last_manual_backup_at: float = 0.0
        self._last_parser_watch: float = 0.0
        self._last_samples_check: float = 0.0
        self._last_soft_allow: float = 0.0
        self._last_trial_check: float = 0.0
        self._last_stop_calibrate: float = 0.0
        self._trial_notified: dict[str, float] = {}
        if missing_token(settings):
            log.warning("TP_PREVIEW=1, но TP_TOKEN пуст: предварительных цен из кэша Aviasales не будет")
        # КТ4, работа 2: предфильтр подписок по кэшу Aviasales; без флага или токена — None, сбор как сейчас
        self.sub_prefilter: SubPrefilter | None = None
        if sub_prefilter_enabled(settings) and self.subs is not None:
            self.sub_prefilter = SubPrefilter(self.subs, settings)
        if sub_prefilter_missing_token(settings):
            log.warning("SUB_PREFILTER=1, но TP_TOKEN пуст: подписки собираются на телефонах каждый раз, как без предфильтра")
        try:
            from .samples import install_sample_hook
            install_sample_hook()
        except Exception:
            log.exception("ошибка установки перехватчика образцов")

    def _api_url(self, method: str) -> str:
        base = (getattr(self.s, "tg_api_base", "") or "").strip().rstrip("/")
        if base:
            return f"{base}/bot{self.s.tg_token}/{method}"
        return API.format(token=self.s.tg_token, method=method)

    async def call(self, method: str, *, retries: int | None = None, **params):
        """Запрос к Bot API. На 429 ждёт retry_after и повторяет, не больше retries раз (retries >= 0).

        retries=None: TG_MAX_RETRIES, а для методов из TG_NO_RETRY_METHODS — 0.
        """
        if retries is None:
            retries = 0 if method in TG_NO_RETRY_METHODS else TG_MAX_RETRIES
        payload = {k: v for k, v in params.items() if v is not None}
        url = self._api_url(method)
        for attempt in range(retries + 1):
            r = await self.http.post(url, json=payload)
            data = r.json()
            if data.get("ok"):
                return data["result"]
            pause = _retry_after(data)
            if pause is None:
                break
            if attempt == retries:
                if retries:
                    log.error("telegram %s: 429 и после %d повторов, чат %s — не доставлено",
                              method, retries, payload.get("chat_id"))
                break
            log.warning("telegram %s: 429, повтор %d из %d через %g с", method, attempt + 1, retries, pause)
            await self._sleep(pause)
        raise RuntimeError(f"telegram {method}: {data}")

    async def send(self, chat_id: int, text: str, reply_markup: dict | None = None):
        chunks = split_html(text)
        last_res = None
        for i, chunk in enumerate(chunks):
            params: dict = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if i == len(chunks) - 1 and reply_markup is not None:
                params["reply_markup"] = reply_markup
            try:
                last_res = await self.call("sendMessage", **params)
            except RuntimeError as e:
                if "can't parse entities" not in str(e):
                    raise
                # разметка сломана (например, неэкранированный текст сайта): лучше без форматирования, чем ничего
                log.warning("telegram отверг HTML, отправляю текстом: %s", e)
                plain = {k: v for k, v in params.items() if k != "parse_mode"}
                last_res = await self.call("sendMessage", **{**plain, "text": html_to_plain(chunk)})
        return last_res

    async def send_photo(
        self,
        chat_id: int,
        png_bytes: bytes,
        caption: str | None = None,
    ):
        data: dict[str, str] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
            data["parse_mode"] = "HTML"
        files = {"photo": ("chart.png", png_bytes, "image/png")}
        try:
            r = await self.http.post(
                self._api_url("sendPhoto"),
                data=data,
                files=files,
            )
            res = r.json()
            if not res.get("ok"):
                raise RuntimeError(f"telegram sendPhoto: {res}")
            return res.get("result")
        except Exception as e:
            log.error("send_photo failed for chat %s: %s", chat_id, e)
            raise

    async def _process_actions(
        self,
        chat_id: int,
        actions: list[Reply | SearchRequest | HistoryRequest],
        message_id: int | None = None,
    ):
        for item in actions:
            if isinstance(item, Reply):
                reply_markup = to_reply_markup(item.keyboard)
                if item.edit and message_id is not None:
                    try:
                        await self.call(
                            "editMessageText",
                            chat_id=chat_id,
                            message_id=message_id,
                            text=item.text,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                    except Exception:
                        await self.send(chat_id, item.text, reply_markup=reply_markup)
                else:
                    if item.text:
                        await self.send(chat_id, item.text, reply_markup=reply_markup)
            elif isinstance(item, SearchRequest):
                await self._run_search(chat_id, item)
            elif isinstance(item, DeepSearchRequest):
                await self._run_deep_search(chat_id, item)
            elif isinstance(item, HistoryRequest):
                await self._handle_history_request(chat_id, item)

    async def _handle_history_request(self, chat_id: int, req: HistoryRequest) -> None:
        try:
            q = req.query
            if self.history is None:
                await self.send(chat_id, "Пока мало данных по этому маршруту, загляните позже")
                return

            def _load_data_and_render():
                stats = self.history.route_stats(q)
                series = self.history.route_series(q)
                site_stats = self.history.cheapest_site_stats(q)

                curve = None
                try:
                    curve = self.history.price_curve()
                except Exception:
                    curve = None

                adv = None
                try:
                    dep_d = q.depart
                    if isinstance(dep_d, datetime):
                        dep_d = dep_d.date()
                    elif isinstance(dep_d, str):
                        try:
                            dep_d = date.fromisoformat(dep_d.strip())
                        except Exception:
                            dep_d = None
                    d = (dep_d - date.today()).days if dep_d is not None else None
                    adv = advice.build_advice(stats, d, curve=curve)
                    if adv is not None and self.s.forecast_enabled and self.history:
                        try:
                            prob = forecast.predict_drop_prob(self.history, q, stats, self.s.forecast_dir)
                            if prob is not None:
                                adv.model_prob = prob
                        except Exception:
                            log.exception("ошибка прогноза модели")
                except Exception:
                    adv = None

                orig = city_name(q.origin)
                dest = city_name(q.destination)

                def _fmt_date(d: Any) -> str:
                    if isinstance(d, (date, datetime)):
                        return d.strftime("%d.%m")
                    if isinstance(d, str):
                        try:
                            return date.fromisoformat(d.strip()).strftime("%d.%m")
                        except Exception:
                            return d
                    return str(d)

                d_str = _fmt_date(q.depart)
                if q.return_date:
                    r_str = _fmt_date(q.return_date)
                    date_title = f"{d_str}–{r_str}"
                else:
                    date_title = d_str
                title = f"{orig} → {dest}, {date_title}"

                median = stats["median"] if stats else None
                now_price = stats["last_price"] if stats else None

                png = None
                if _history_is_enough(series):
                    png = charts.render_price_chart(series, median, title, now_price=now_price)
                return stats, series, site_stats, png, adv

            stats, series, site_stats, png, adv = await asyncio.to_thread(_load_data_and_render)

            lines = ["📊 <b>История цены</b>"]
            sum_lines = analytics.summary_lines(stats, site_stats)
            if sum_lines:
                lines.extend(sum_lines)

            adv_lines = advice.format_advice(adv) if adv else []
            if adv_lines:
                lines.append("")
                lines.extend(adv_lines)

            caption = "\n".join(lines)
            if len(caption) > 1024:
                if adv_lines and len(adv_lines) >= 3 and adv_lines[-1] in lines:
                    lines.remove(adv_lines[-1])
                    caption = "\n".join(lines)
                if len(caption) > 1024:
                    caption = caption[:1024]

            if png is not None:
                await self.send_photo(chat_id, png, caption=caption)
            elif stats is not None or series:
                note = (
                    "Истории по этому билету пока мало: график появится, когда накопятся замеры "
                    "за несколько дней. Включите «🔔 Следить за ценой», и бот будет их собирать."
                )
                if _history_is_enough(series):
                    await self.send(chat_id, caption)
                else:
                    await self.send(chat_id, "📊 <b>История цены</b>\n" + note)
            else:
                await self.send(chat_id, "Пока мало данных по этому маршруту, загляните позже")
        except Exception:
            log.exception("history chart failed")
            await self.send(chat_id, "Не удалось построить график")

    def _search_budget_wait(self, chat_id: int, now: float | None = None) -> float:
        """Секунды до свободного места в часовом бюджете поисков бота; 0 — искать можно.

        Бюджет выключен (SEARCH_BUDGET_PER_HOUR=0) или это админ — всегда 0.
        """
        budget = getattr(self.s, "search_budget_per_hour", 0)
        if budget <= 0 or chat_id in self.s.tg_allowed_ids:
            return 0.0
        ts = time.time() if now is None else now
        cutoff = ts - SEARCH_BUDGET_WINDOW_SECONDS
        self._budget_times = [t for t in self._budget_times if t > cutoff]
        if len(self._budget_times) < budget:
            return 0.0
        return self._budget_times[len(self._budget_times) - budget] + SEARCH_BUDGET_WINDOW_SECONDS - ts

    def _note_search_budget(self, chat_id: int, now: float | None = None) -> None:
        """Засчитывает старт поиска человека в часовой бюджет бота (админы не в счёт)."""
        if getattr(self.s, "search_budget_per_hour", 0) <= 0 or chat_id in self.s.tg_allowed_ids:
            return
        ts = time.time() if now is None else now
        self._budget_times = [*self._budget_times, ts]

    async def _refuse_over_budget(self, chat_id: int, wait_seconds: float) -> None:
        """Вежливый отказ сверх бюджета: лимит человека не трогаем, диалог не оставляем в SEARCHING."""
        log.info("бюджет поисков на бота исчерпан, отказ chat=%s, ждать %.0f с", chat_id, wait_seconds)
        session = self.dialog.sessions.get(chat_id)
        if session is not None and session.step == Step.SEARCHING:
            session.step = Step.DONE
        minutes = max(1, math.ceil(wait_seconds / 60))
        await self.send(
            chat_id,
            f"🙏 Сейчас слишком много поисков, бот не успевает. Попробуйте через {minutes} мин, "
            "ваш дневной лимит не списан.",
        )

    def _leave_searching(self, chat_id: int) -> None:
        """SEARCHING → DONE; другой шаг (успех уже поставил DONE, человек начал новый диалог) не трогаем.

        Диалог ставит SEARCHING до поиска. Снимает его тот, кто держит busy, в finally рядом
        с busy.discard (живой и глубокий поиск), а отказ или исключение до busy.add — сразу. Иначе на любой
        текст человек получает «⏳ Поиск ещё идёт» навсегда.
        """
        session = self.dialog.sessions.get(chat_id)
        if session is not None and session.step == Step.SEARCHING:
            session.step = Step.DONE

    def _try_charge_search(self, chat_id: int) -> tuple[bool, float | None]:
        """Списывает суточную попытку поиска: (можно искать, момент списания).

        Момент списания нужен возврату (_refund_search): возвращаем за тот день, в который списали.
        Администратор — (True, None): ему не списываем и не возвращаем. Лимит исчерпан — (False, None).
        """
        if chat_id in self.s.tg_allowed_ids:
            return True, None
        charged_at = self.users.charge_search(chat_id, self.s.daily_search_limit)
        return charged_at is not None, charged_at

    def _refund_search(self, chat_id: int, charged_at: float) -> None:
        """Возвращает попытку, списанную в charged_at: поиск упал или ни один сайт не ответил.

        Ошибка базы здесь не должна ломать ответ человеку: она только в лог.
        """
        try:
            self.users.refund_search(chat_id, charged_at)
        except Exception:
            log.exception("не удалось вернуть попытку поиска, chat_id=%s", chat_id)
            return
        log.info("попытка поиска возвращена, chat_id=%s", chat_id)

    async def _run_search(self, chat_id: int, req: SearchRequest):
        if chat_id in self.busy:
            # Поиск этого человека уже идёт: шаг не трогаем, SEARCHING снимет его finally
            await self.send(chat_id, "⏳ Предыдущий поиск ещё идёт, подождите.")
            return
        charged_at: float | None = None  # момент списания суточной попытки; None — не списывали
        try:
            budget_wait = self._search_budget_wait(chat_id)
            # Сверх бюджета дневной лимит человека не списываем
            within_limit = False
            if budget_wait <= 0:
                within_limit, charged_at = self._try_charge_search(chat_id)
            if within_limit:
                self._note_search_budget(chat_id)
        except Exception:
            # Бюджет или SQLite (database is locked и т.п.) до busy.add: снять SEARCHING некому, кроме нас
            log.exception("не получилось начать поиск, chat_id=%s", chat_id)
            if charged_at is not None:  # списали, а поиск так и не начался
                self._refund_search(chat_id, charged_at)
            self._leave_searching(chat_id)
            await self.send(chat_id, "⚠️ Не получилось начать поиск, попробуйте ещё раз.")
            return
        if budget_wait > 0:
            await self._refuse_over_budget(chat_id, budget_wait)
            return
        if not within_limit:
            self._leave_searching(chat_id)
            await self.send(
                chat_id,
                f"😴 На сегодня лимит поисков исчерпан ({self.s.daily_search_limit}). Завтра можно снова, "
                "отслеживания продолжают работать.",
            )
            return
        self.busy.add(chat_id)
        q = req.query
        baggage_mode = req.baggage_mode
        wait_msg_id = None
        updater = None
        # Попытка остаётся списанной, только если хоть один сайт ответил и поиск дошёл до конца без исключения
        keep_charge = False
        try:
            enabled_sites = [s for s in self.s.sites if s.enabled]
            header = (
                f"🔍 <b>Ищу билеты</b>\n"
                f"{escape(city_name(q.origin))} → {escape(city_name(q.destination))}, {date_ru(q.depart)}"
            )
            footer = "<i>Опрашиваю сервисы, обычно до 30 секунд…</i>"
            lines = [header, ""]
            if enabled_sites:
                lines.extend(f"⏳ {escape(s.name)}" for s in enabled_sites)
                lines.append("")
            lines.append(footer)
            initial_wait_text = "\n".join(lines)

            wait_msg = await self.send(chat_id, initial_wait_text)
            if isinstance(wait_msg, dict):
                wait_msg_id = wait_msg.get("message_id")

            updater = WaitMessageUpdater(
                bot=self,
                chat_id=chat_id,
                message_id=wait_msg_id,
                sites=enabled_sites,
                header=header,
                footer=footer,
            )

            watch: SiteWatch | None = None
            if getattr(self.s, "card_early", False):
                watch = SiteWatch(
                    updater.on_site_done,
                    live_site_names(self.s),
                    early_seconds=self.s.card_early_seconds,
                    early_sites=self.s.card_early_sites,
                )

            self._active_searches += 1
            t_search0 = time.monotonic()
            t_loop0 = asyncio.get_running_loop().time()  # ранняя карточка: таймауты asyncio идут по часам цикла
            timed_out = False
            search_task: asyncio.Task | None = None
            early: EarlyCard | None = None
            preview_task: asyncio.Task | None = None  # П32: строка кэша Aviasales в сообщении ожидания
            search_id = uuid.uuid4().hex[:8]
            try:
                search_task = asyncio.create_task(
                    _search_call(
                        search,
                        q,
                        self.s,
                        priority=0,
                        search_id=search_id,
                        samples_dir=self.s.storage_dir / "samples",
                        on_site_done=updater.on_site_done if watch is None else watch.on_site_done,
                        fresh_cache=getattr(self, "fresh_cache", None),
                        fresh_max_age=float(getattr(self.s, "fresh_max_age_seconds", 600.0)),
                    )
                )
                if preview_enabled(self.s):
                    preview_task = asyncio.create_task(
                        run_preview(updater, q, req.criteria, self.s, t_search0, chat_id)
                    )
                if watch is not None:
                    early = await self._early_card_phase(chat_id, req, watch, search_task, t_search0, t_loop0)
                if self.s.live_safety_seconds > 0:
                    safety_left = self.s.live_safety_seconds
                    if watch is not None:  # часть предохранителя ушла на раннюю карточку
                        safety_left = max(0.0, safety_left - (asyncio.get_running_loop().time() - t_loop0))
                    done, pending = await asyncio.wait(
                        [search_task],
                        timeout=safety_left,
                    )
                    timed_out = search_task in pending
                else:
                    await search_task
                    timed_out = False

                if timed_out:
                    search_task.cancel()
                    await asyncio.wait([search_task], timeout=5.0)
                    try:
                        search_task.exception()
                    except (asyncio.CancelledError, asyncio.InvalidStateError):
                        pass
            finally:
                self._active_searches -= 1
                preview = await stop_preview(preview_task)  # кэш не ответил к концу поиска — строки уже не будет

            try:
                await updater.flush()
            except Exception:
                pass

            if not timed_out:
                assert search_task is not None
                results = search_task.result()
            else:
                answered_sites = dict(updater.results_by_site)
                results = []
                for s in enabled_sites:
                    if s.name in answered_sites:
                        results.append(answered_sites[s.name])
                    else:
                        results.append(
                            SiteResult(
                                site=s.name,
                                ok=False,
                                error="сайт временно недоступен",
                                offers=[],
                            )
                        )
                for name, res in answered_sites.items():
                    if not any(s.name == name for s in enabled_sites):
                        results.append(res)

            keep_charge = any(r.ok for r in results)
            self._record_metrics("user", results)
            if self.metrics is not None and results:
                total_seconds = time.monotonic() - t_search0
                self.metrics.record_search(  # type: ignore[attr-defined]
                    "user",
                    total_seconds,
                    results,
                    queue_seconds=0.0,
                    **card_metrics(early, total_seconds, results, req.criteria, baggage_mode),
                    **preview_metrics(preview),
                )

            results = assign_ids(results)
            try:
                await asyncio.to_thread(self.history.annotate, q, results)
            except Exception:
                log.exception("история цен недоступна")
            if is_total_technical_failure(results):
                log_total_technical_failure(search_id, q, results, source="live", settings=self.s)
                session = self._card_session(chat_id, req)
                reply_markup = to_reply_markup([[("🔎 Новый поиск", f"new:{session.dialog_id}")]])
                await self.send(chat_id, TECH_FAILURE_USER_MESSAGE, reply_markup=reply_markup)
                self.store.put(
                    chat_id,
                    req.query,
                    results,
                    req.baggage_mode,
                    [],
                    criteria=req.criteria,
                    pool=[],
                    shown=0,
                    view="compact",
                )
            else:
                view = await self._compact_view(req, results)
                if early is None:
                    session = self._card_session(chat_id, req)
                    reply_markup = to_reply_markup(compact_keyboard(session.dialog_id, has_more=view.has_more))
                    await self._send_chunks(chat_id, view.chunks, reply_markup)
                else:
                    await self._finish_early_card(chat_id, early, view)
                self._put_view(chat_id, req, view)
        except Exception as e:
            keep_charge = False
            log.exception("search failed")
            await self.send(chat_id, f"⚠️ {escape(friendly_error(e))}")
        finally:
            if charged_at is not None and not keep_charge:
                self._refund_search(chat_id, charged_at)
            # Без await между ними: иначе новый поиск успеет взять busy, а мы снимем его SEARCHING
            self.busy.discard(chat_id)
            self._leave_searching(chat_id)
            if wait_msg_id is not None:
                # без повторов на 429: уборка сообщения ожидания не должна держать конец поиска
                try:
                    await self.call("deleteMessage", retries=0, chat_id=chat_id, message_id=wait_msg_id)
                except Exception:
                    try:
                        await self.call(
                            "editMessageText", retries=0, chat_id=chat_id, message_id=wait_msg_id, text="Готово"
                        )
                    except Exception:
                        pass

    async def _history_hint_line(self, q: Query, filtered: list[SiteResult]) -> str | None:
        """Строка «ниже/выше обычного» для карточки по истории маршрута; None — не показывать."""
        settings = getattr(self, "settings", self.s)
        if not (getattr(settings, "history_hint", True) and self.history is not None):
            return None
        try:
            ok_offers = [o for r in filtered if r.ok for o in r.offers]
            if not ok_offers:
                return None
            best_price = min(o.price for o in ok_offers)
            now = time.time()
            since = now - analytics.HINT_WINDOW_DAYS * 86400.0
            route_prices = await asyncio.to_thread(self.history.route_search_minima, q, since, now)
            return analytics.history_hint_line(best_price, route_prices)
        except Exception as exc:
            log.warning("Ошибка вычисления history_hint_line: %s", exc)
            return None

    async def _compact_view(
        self, req: SearchRequest, results: list[SiteResult], pending_sites: list[str] | None = None
    ) -> CompactView:
        """Карточка живого поиска по выдаче: фильтры и багаж человека, подсказка истории, сводка.

        pending_sites — сайты, которые ещё ищут (ранняя карточка): строка «⏳ <сайт> ещё ищет».
        """
        filtered_crit, dropped_criteria = apply_criteria(results, req.criteria)
        filtered, dropped_baggage = filter_by_baggage(filtered_crit, req.baggage_mode)
        hint_line = await self._history_hint_line(req.query, filtered)
        extra = {"pending_sites": pending_sites} if pending_sites else {}
        chunks, flat, pool = build_compact_report(
            req.query,
            filtered,
            req.criteria,
            baggage_mode=req.baggage_mode,
            dropped_baggage=dropped_baggage,
            dropped_criteria=dropped_criteria,
            history_hint=hint_line,
            **extra,
        )
        return CompactView(chunks, flat, pool, filtered, dropped_criteria, dropped_baggage)

    def _card_session(self, chat_id: int, req: SearchRequest) -> Session:
        """Диалог карточки: шаг DONE (сессии нет или без id — новая), кнопки карточки — по её dialog_id."""
        q = req.query
        session = self.dialog.sessions.get(chat_id)
        if session is None or not session.dialog_id:
            session = Session(
                step=Step.DONE,
                origin=q.origin,
                destination=q.destination,
                depart=q.depart,
                return_date=q.return_date,
                adults=q.adults,
                baggage_mode=req.baggage_mode,
                criteria=req.criteria,
                dialog_id=secrets.token_hex(2),
            )
            self.dialog.sessions[chat_id] = session
        else:
            session.step = Step.DONE
        return session

    async def _send_chunks(self, chat_id: int, chunks: list[str], reply_markup: dict | None) -> None:
        """Части карточки по порядку; клавиатура — на последней."""
        for i, chunk in enumerate(chunks):
            rm = reply_markup if i == len(chunks) - 1 else None
            await self.send(chat_id, chunk, reply_markup=rm)

    def _put_view(self, chat_id: int, req: SearchRequest, view: CompactView) -> None:
        """Снимок выдачи для кнопок и номеров билетов — по той выдаче, что в карточке."""
        self.store.put(
            chat_id,
            req.query,
            view.filtered,
            req.baggage_mode,
            view.flat,
            criteria=req.criteria,
            pool=view.pool,
            shown=len(view.flat),
            view="compact",
            dropped_baggage=view.dropped_baggage,
            dropped_criteria=view.dropped_criteria,
        )

    async def _early_card_phase(
        self,
        chat_id: int,
        req: SearchRequest,
        watch: SiteWatch,
        search_task: asyncio.Task,
        t_search0: float,
        t_loop0: float,
    ) -> EarlyCard | None:
        """П31: ждёт, пока пора (SiteWatch.due), и шлёт раннюю карточку; поиск при этом идёт дальше.

        None — ранней карточки нет: поиск кончился раньше, сработал предохранитель или карточка не ушла.
        Тогда, как без флага, одна карточка в конце.
        """
        loop = asyncio.get_running_loop()
        safety = self.s.live_safety_seconds
        tried = -1  # сколько сайтов ответило при прошлой попытке, когда показать было нечего
        while not search_task.done():
            watch.changed.clear()
            elapsed = loop.time() - t_loop0
            safety_left = safety - elapsed if safety > 0 else None
            if safety_left is not None and safety_left <= 0:
                return None
            if watch.due(elapsed) and len(watch.results) != tried:
                tried = len(watch.results)
                try:
                    card = await self._send_early_card(chat_id, req, watch, t_search0)
                except Exception:
                    log.exception("ранняя карточка не ушла, chat_id=%s: будет одна карточка в конце", chat_id)
                    return None
                if card is not None:
                    return card
                continue
            await watch.wait(search_task, watch.next_timeout(elapsed, safety_left))
        return None

    async def _send_early_card(
        self, chat_id: int, req: SearchRequest, watch: SiteWatch, t_search0: float
    ) -> EarlyCard | None:
        """Ранняя карточка по ответившим сайтам; None — показать нечего (после фильтров пусто) или не влезла."""
        # момент «пора», до сборки и отправки — как total_seconds без флага: снят до сборки полной карточки
        seconds = time.monotonic() - t_search0
        answered = watch.results
        order = [s.name for s in self.s.sites]
        results = [answered[name] for name in order if name in answered] + [
            res for name, res in answered.items() if name not in order
        ]
        results = list(assign_ids(results))
        view = await self._compact_view(req, results, pending_sites=watch.pending())
        if not view.pool or len(view.chunks) != 1:
            log.info("ранняя карточка отложена, chat_id=%s: билетов %d, частей %d",
                     chat_id, len(view.pool), len(view.chunks))
            return None
        session = self._card_session(chat_id, req)
        reply_markup = to_reply_markup(compact_keyboard(session.dialog_id, has_more=view.has_more))
        sent = await self.send(chat_id, view.chunks[0], reply_markup=reply_markup)
        # карточка у человека: дальше ничто не должно вернуть None, иначе в конце уйдёт вторая карточка
        card = EarlyCard(
            message_id=sent.get("message_id") if isinstance(sent, dict) else None,
            dialog_id=session.dialog_id,
            seconds=seconds,
            sites_ok=sites_with_prices(results),
            min_price=min_price(view.filtered),
        )
        try:
            self._put_view(chat_id, req, view)
        except Exception:
            log.exception("снимок ранней карточки не сохранён, chat_id=%s: кнопки заработают с полной", chat_id)
        log.info("ранняя карточка, chat_id=%s: %.1f с, сайтов с ценами %d", chat_id, seconds, card.sites_ok)
        return card

    async def _finish_early_card(self, chat_id: int, early: EarlyCard, view: CompactView) -> None:
        """Ранняя карточка → полная: та же карточка правится (клавиатура на ней), что не влезло — после неё.

        Карточку не поправить (её удалили и т. п.) — полная уходит новой карточкой, как без флага.
        """
        if not view.chunks:
            return
        reply_markup = to_reply_markup(compact_keyboard(early.dialog_id, has_more=view.has_more))
        if await self._edit_card(chat_id, early.message_id, view.chunks[0], reply_markup):
            await self._send_chunks(chat_id, view.chunks[1:], None)
            return
        await self._send_chunks(chat_id, view.chunks, reply_markup)

    async def _edit_card(self, chat_id: int, message_id: int | None, text: str, reply_markup: dict) -> bool:
        """Правит карточку; True — она показывает text (правка прошла или Telegram ответил «not modified»)."""
        if message_id is None:
            return False
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        }
        try:
            try:
                await self.call("editMessageText", **params)
            except RuntimeError as e:
                if "can't parse entities" not in str(e):
                    raise
                # как в send: разметка сломана (текст сайта) — лучше без форматирования, чем старая карточка
                log.warning("telegram отверг HTML правки карточки, правлю текстом: %s", e)
                plain = {k: v for k, v in params.items() if k != "parse_mode"}
                await self.call("editMessageText", **{**plain, "text": html_to_plain(text)})
        except Exception as e:
            if "not modified" in str(e).lower():
                log.info("ранняя карточка уже такая, правка не нужна, chat_id=%s", chat_id)
                return True
            log.warning("ранняя карточка не поправлена, chat_id=%s: %s — полная уйдёт новым сообщением", chat_id, e)
            return False
        return True

    async def _run_deep_search(self, chat_id: int, req: DeepSearchRequest) -> None:
        q = req.query
        baggage_mode = req.baggage_mode
        criteria = req.criteria
        snap = req.snapshot or self.store.get(chat_id)
        if snap is None:
            await self.send(chat_id, "Сначала запустите обычный поиск")
            return

        # 1. Проверяем кеш полной выдачи
        cached = self.deep_cache.get(q)
        if cached is not None:
            results, age_seconds = cached
            age_min = max(1, int(round(age_seconds / 60)))
            filtered_crit, dropped_criteria = apply_criteria(results, criteria)
            filtered, dropped_baggage = filter_by_baggage(filtered_crit, baggage_mode)
            chunks, full_flat = build_report(
                q,
                filtered,
                baggage_mode=baggage_mode,
                dropped=dropped_baggage,
                title=f"🔬 Глубокий поиск: полная выдача\n<i>из кеша, возраст {age_min} мин</i>",
            )
            session = self.dialog.sessions.get(chat_id)
            if session is None or not session.dialog_id:
                session = Session(
                    step=Step.DONE,
                    origin=q.origin,
                    destination=q.destination,
                    depart=q.depart,
                    return_date=q.return_date,
                    adults=q.adults,
                    baggage_mode=baggage_mode,
                    criteria=criteria,
                    dialog_id=secrets.token_hex(2),
                )
                self.dialog.sessions[chat_id] = session
            else:
                session.step = Step.DONE

            kb = full_keyboard(session.dialog_id)
            reply_markup = to_reply_markup(kb)
            for i, chunk in enumerate(chunks):
                rm = reply_markup if i == len(chunks) - 1 else None
                await self.send(chat_id, chunk, reply_markup=rm)

            self.store.put(
                chat_id,
                q,
                filtered,
                baggage_mode,
                full_flat,
                criteria=criteria,
                pool=full_flat,
                shown=len(full_flat),
                view="full",
                dropped_baggage=dropped_baggage,
                dropped_criteria=dropped_criteria,
            )
            return

        # 2. Кеша нет: проверяем занятость чата
        if chat_id in self.busy:
            await self.send(chat_id, "⏳ Предыдущий поиск ещё идёт, подождите.")
            return

        # 3. Бюджет поисков на бота: сверх него отказ до списания лимита человека
        budget_wait = self._search_budget_wait(chat_id)
        if budget_wait > 0:
            await self._refuse_over_budget(chat_id, budget_wait)
            return

        # 4. Проверяем и списываем дневной лимит поиска
        within_limit, charged_at = self._try_charge_search(chat_id)
        if not within_limit:
            await self.send(
                chat_id,
                f"😴 На сегодня лимит поисков исчерпан ({self.s.daily_search_limit}). Завтра можно снова, "
                "отслеживания продолжают работать.",
            )
            return

        self._note_search_budget(chat_id)
        self.busy.add(chat_id)
        wait_msg_id = None
        updater = None
        # Попытка остаётся списанной, только если хоть один сайт ответил и поиск дошёл до конца без исключения
        keep_charge = False
        try:
            enabled_sites = [s for s in self.s.sites if s.enabled]
            header = (
                f"🔎 <b>Ищу глубже: жду полную выдачу со всех сайтов, это до 2 минут</b>\n"
                f"{escape(city_name(q.origin))} → {escape(city_name(q.destination))}, {date_ru(q.depart)}"
            )
            footer = "<i>Ищу глубже: жду полную выдачу со всех сайтов, это до 2 минут</i>"
            lines = [header, ""]
            if enabled_sites:
                lines.extend(f"⏳ {escape(s.name)}" for s in enabled_sites)
                lines.append("")
            lines.append(footer)
            initial_wait_text = "\n".join(lines)

            wait_msg = await self.send(chat_id, initial_wait_text)
            if isinstance(wait_msg, dict):
                wait_msg_id = wait_msg.get("message_id")

            updater = WaitMessageUpdater(
                bot=self,
                chat_id=chat_id,
                message_id=wait_msg_id,
                sites=enabled_sites,
                header=header,
                footer=footer,
            )

            self._active_searches += 1
            t_search0 = time.monotonic()
            timed_out = False
            search_task: asyncio.Task | None = None
            search_id = uuid.uuid4().hex[:8]
            try:
                search_task = asyncio.create_task(
                    _search_call(
                        search,
                        q,
                        self.s,
                        priority=0,
                        deep=True,
                        search_id=search_id,
                        samples_dir=self.s.storage_dir / "samples",
                        on_site_done=updater.on_site_done,
                        fresh_cache=getattr(self, "fresh_cache", None),
                        fresh_max_age=0.0,
                    )
                )
                deep_timeout = getattr(self.s, "deep_safety_seconds", 150.0)
                if deep_timeout > 0:
                    done, pending = await asyncio.wait(
                        [search_task],
                        timeout=deep_timeout,
                    )
                    timed_out = search_task in pending
                else:
                    await search_task
                    timed_out = False

                if timed_out:
                    search_task.cancel()
                    await asyncio.wait([search_task], timeout=5.0)
                    try:
                        search_task.exception()
                    except (asyncio.CancelledError, asyncio.InvalidStateError):
                        pass
            finally:
                self._active_searches -= 1

            try:
                await updater.flush()
            except Exception:
                pass

            if not timed_out:
                assert search_task is not None
                results = search_task.result()
            else:
                answered_sites = dict(updater.results_by_site)
                results = []
                for s in enabled_sites:
                    if s.name in answered_sites:
                        results.append(answered_sites[s.name])
                    else:
                        results.append(
                            SiteResult(
                                site=s.name,
                                ok=False,
                                error="сайт временно недоступен",
                                offers=[],
                            )
                        )
                for name, res in answered_sites.items():
                    if not any(s.name == name for s in enabled_sites):
                        results.append(res)

            keep_charge = any(r.ok for r in results)
            self._record_metrics("user", results)
            if self.metrics is not None and results:
                self.metrics.record_search(  # type: ignore[attr-defined]
                    "user",
                    time.monotonic() - t_search0,
                    results,
                    queue_seconds=0.0,
                    cls="deep",
                )

            # Сохраняем в DeepCache
            # кладём в кеш только полную выдачу: пустые, неполные и упавшие сайты оставили бы дыру на 15 минут
            if results and all(r.ok and r.offers and not r.partial for r in results):
                self.deep_cache.put(q, results)

            results = assign_ids(results)
            try:
                await asyncio.to_thread(self.history.annotate, q, results)
            except Exception:
                log.exception("история цен недоступна")

            if is_total_technical_failure(results):
                log_total_technical_failure(search_id, q, results, source="deep", settings=self.s)
                session = self.dialog.sessions.get(chat_id)
                if session is None or not session.dialog_id:
                    session = Session(
                        step=Step.DONE,
                        origin=q.origin,
                        destination=q.destination,
                        depart=q.depart,
                        return_date=q.return_date,
                        adults=q.adults,
                        baggage_mode=baggage_mode,
                        criteria=criteria,
                        dialog_id=secrets.token_hex(2),
                    )
                    self.dialog.sessions[chat_id] = session
                else:
                    session.step = Step.DONE
                reply_markup = to_reply_markup([[("🔎 Новый поиск", f"new:{session.dialog_id}")]])
                await self.send(chat_id, TECH_FAILURE_USER_MESSAGE, reply_markup=reply_markup)
                self.store.put(
                    chat_id,
                    q,
                    results,
                    baggage_mode,
                    [],
                    criteria=criteria,
                    pool=[],
                    shown=0,
                    view="full",
                )
            else:
                filtered_crit, dropped_criteria = apply_criteria(results, criteria)
                filtered, dropped_baggage = filter_by_baggage(filtered_crit, baggage_mode)
                chunks, full_flat = build_report(
                    q,
                    filtered,
                    baggage_mode=baggage_mode,
                    dropped=dropped_baggage,
                    title="🔬 Глубокий поиск: полная выдача",
                )

                session = self.dialog.sessions.get(chat_id)
                if session is None or not session.dialog_id:
                    session = Session(
                        step=Step.DONE,
                        origin=q.origin,
                        destination=q.destination,
                        depart=q.depart,
                        return_date=q.return_date,
                        adults=q.adults,
                        baggage_mode=baggage_mode,
                        criteria=criteria,
                        dialog_id=secrets.token_hex(2),
                    )
                    self.dialog.sessions[chat_id] = session
                else:
                    session.step = Step.DONE

                kb = full_keyboard(session.dialog_id)
                reply_markup = to_reply_markup(kb)
                for i, chunk in enumerate(chunks):
                    rm = reply_markup if i == len(chunks) - 1 else None
                    await self.send(chat_id, chunk, reply_markup=rm)

                self.store.put(
                    chat_id,
                    q,
                    filtered,
                    baggage_mode,
                    full_flat,
                    criteria=criteria,
                    pool=full_flat,
                    shown=len(full_flat),
                    view="full",
                    dropped_baggage=dropped_baggage,
                    dropped_criteria=dropped_criteria,
                )
        except Exception as e:
            keep_charge = False
            log.exception("deep search failed")
            await self.send(chat_id, f"⚠️ {escape(friendly_error(e))}")
        finally:
            if charged_at is not None and not keep_charge:
                self._refund_search(chat_id, charged_at)
            # Пока шёл глубокий поиск, человек мог нажать «Искать»: отказ «занят» оставил SEARCHING
            self.busy.discard(chat_id)
            self._leave_searching(chat_id)
            if wait_msg_id is not None:
                # без повторов на 429: уборка сообщения ожидания не должна держать конец поиска
                try:
                    await self.call("deleteMessage", retries=0, chat_id=chat_id, message_id=wait_msg_id)
                except Exception:
                    try:
                        await self.call(
                            "editMessageText", retries=0, chat_id=chat_id, message_id=wait_msg_id, text="Готово"
                        )
                    except Exception:
                        pass

    async def _is_registered(self, user_id: int) -> bool:
        """Есть ли человек в users; запрос в отдельном потоке, найденного больше не ищем."""
        if await asyncio.to_thread(self.users.get, user_id) is not None:
            self._known_users.add(user_id)
            return True
        return False

    async def _sync_new_people_day(self, now: float) -> None:
        """Счётчик новых людей за местные сутки: из базы (в отдельном потоке) раз в сутки, дальше в памяти."""
        day = _local_day_start(now)
        if self._new_day_start == day:
            return
        count = await asyncio.to_thread(self.users.count_since_created, day)
        if self._new_day_start != day:  # пока считали, параллельный обработчик мог уже завести счётчик
            self._new_day_start = day
            self._new_day_count = count

    async def _new_person_over_limit(self, user: dict, chat: dict | None) -> bool:
        """TG_OPEN=1 и NEW_USERS_PER_DAY: новый человек сверх лимита на сегодня (известных и админов пускаем).

        Выключено (0) — без обращений к базе. Известные id — из памяти, остальное — не в цикле событий.
        """
        limit = getattr(self.s, "new_users_per_day", 0)
        if limit <= 0 or not self.s.tg_open:
            return False
        user_id = user.get("id")
        if not isinstance(user_id, int) or user.get("is_bot") or user_id in self.s.tg_allowed_ids:
            return False
        if chat is not None and chat.get("type", "private") != "private":
            return False  # группы _admit отклоняет молча, как раньше
        if user_id in self._known_users:
            return False
        try:
            if await self._is_registered(user_id):
                return False
            await self._sync_new_people_day(time.time())
        except Exception:
            log.exception("не удалось проверить лимит новых людей")
            return False
        if user_id in self._known_users:
            return False  # параллельное сообщение того же человека уже заняло ему место
        if self._new_day_count >= limit:
            log.info("лимит новых людей на сегодня (%s) исчерпан, отказ user=%s", limit, user_id)
            return True
        # место занимаем сразу: _admit регистрирует человека следом, без await между ними
        self._new_day_count += 1
        self._known_users.add(user_id)
        return False

    def _admit(self, user: dict, chat: dict | None) -> bool:
        """Пускает администраторов и (в открытом режиме) любого человека из личного чата; регистрирует в users."""
        user_id = user.get("id")
        if not isinstance(user_id, int) or user.get("is_bot"):
            return False
        is_admin = user_id in self.s.tg_allowed_ids
        if not is_admin:
            if not self.s.tg_open:
                return False
            # подписки привязаны к tg id = id личного чата, группы и каналы не обслуживаем
            if chat is not None and chat.get("type", "private") != "private":
                return False
        try:
            rec = self.users.register(user_id, user.get("username"), user.get("first_name"))
        except Exception:
            log.exception("не удалось записать пользователя")
            return is_admin
        self._known_users.add(user_id)
        return is_admin or not rec.blocked

    async def handle(self, msg: dict):
        chat_id = msg["chat"]["id"]
        if await self._new_person_over_limit(msg.get("from", {}), msg.get("chat")):
            await self.send(chat_id, NEW_PEOPLE_FULL_TEXT)
            return
        if not self._admit(msg.get("from", {}), msg.get("chat")):
            return
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0] if text else ""
        if cmd == "/admin":
            if msg.get("from", {}).get("id") in self.s.tg_allowed_ids:
                await self._show_admin_panel(chat_id, section="home")
            return
        if cmd == "/phone":
            if msg.get("from", {}).get("id") in self.s.tg_allowed_ids:
                await self._phone_command(chat_id, text)
            return
        if text.startswith(("/stats", "/block", "/unblock")):
            if msg.get("from", {}).get("id") in self.s.tg_allowed_ids:
                await self._admin_command(chat_id, text)
            return
        actions = self.dialog.on_text(chat_id, text)
        self._save_chat_state(chat_id)
        try:
            await self._process_actions(chat_id, actions)
        finally:
            self._save_chat_state(chat_id)

    def _save_chat_state(self, chat_id: int | str) -> None:
        """DB_SINGLE=1: сессия и выдача чата — в avia.sqlite, если изменились. Ошибка базы — только в лог."""
        if self.chat_state is None:
            return
        try:
            self.chat_state.save_chat(chat_id, self.dialog.sessions.get(chat_id), self.store.peek(chat_id))
        except Exception:
            log.exception("не удалось сохранить сессию и выдачу, chat_id=%s", chat_id)

    def _stats_text(self) -> str:
        """Текст /stats. Синхронный: читает users, историю цен и подписки из SQLite."""
        st = self.users.stats()
        lines = [
            f"Людей: {st['users']} (заблокировано {st['blocked']})",
            f"Поисков сегодня: {st['today']}, всего: {st['searches']}",
            "",
            "Последние:",
        ]
        for u in self.users.recent(10):
            name = f"@{u.username}" if u.username else (u.first_name or "—")
            mark = " 🚫" if u.blocked else ""
            lines.append(f"{u.tg_id} {escape(name)} · поисков {u.total_searches}{mark}")

        # Дополнительные блоки аналитики
        # 1. Популярные маршруты (7 дней)
        try:
            if self.history is not None:
                routes = self.history.popular_routes(5, 7)
                lines.append("")
                lines.append("Популярные маршруты (7 дней):")
                if routes:
                    for orig, dest, count in routes:
                        lines.append(f"{escape(city_name(orig))} → {escape(city_name(dest))}: {count}")
                else:
                    lines.append("—")
        except Exception:
            log.exception("stats: popular_routes failed")

        # 2. Уведомления по причинам (7 дней)
        try:
            if self.subs is not None:
                since_ts = time.time() - 7 * 86400.0
                reasons_dict = self.subs.notification_reason_counts(since_ts)
                lines.append("")
                lines.append("Уведомления по причинам (7 дней):")
                if reasons_dict:
                    for r_name, r_cnt in reasons_dict.items():
                        lines.append(f"{escape(r_name)}: {r_cnt}")
                else:
                    lines.append("—")
        except Exception:
            log.exception("stats: notification_reason_counts failed")

        # 3. Очередь проверок
        try:
            if self.subs is not None:
                now_ts = time.time()
                today_d = (
                    self.dialog.today()
                    if hasattr(self, "dialog") and hasattr(self.dialog, "today") and callable(self.dialog.today)
                    else date.today()
                )
                ov = self.subs.overdue_stats(now_ts, today_d)
                lines.append("")
                lines.append("Очередь проверок:")
                lines.append(
                    f"Подписок {ov.get('total', 0)}, просрочено {ov.get('overdue', 0)}, максимум отстаёт на {ov.get('max_lag_minutes', 0)} мин"
                )
        except Exception:
            log.exception("stats: overdue_stats failed")

        # 4. Мак работал сегодня
        try:
            if self.history is not None:
                now_ts = time.time()
                now_dt = datetime.fromtimestamp(now_ts)
                start_of_day = datetime(now_dt.year, now_dt.month, now_dt.day).timestamp()
                cov = self.history.coverage(start_of_day, now_ts)
                covered_s = cov.get("covered_seconds", 0.0)
                gaps = cov.get("gaps", [])
                worked_h = int(round(covered_s / 3600.0))
                total_h = int(round(max(0.0, now_ts - start_of_day) / 3600.0))
                lines.append("")
                lines.append("Мак работал сегодня:")
                lines.append(f"Работал {worked_h} ч из {total_h}, пропусков {len(gaps)}")
        except Exception:
            log.exception("stats: coverage failed")

        # 5. Фоновый сбор цен
        try:
            lines.append("")
            if self.s.bg_collect:
                n = self.bg_collector.done_today if self.bg_collector is not None else 0
                m = self.s.bg_collect_max_per_day
                lines.append(f"Фоновый сбор: сегодня {n} из {m}")
            else:
                lines.append("Фоновый сбор: выключен")
        except Exception:
            log.exception("stats: bg_collect failed")

        lines.append("")
        lines.append("Подробнее: /admin")

        return "\n".join(lines)

    async def _admin_command(self, chat_id: int, text: str) -> None:
        """/stats — сводка и последние люди; /block <id>, /unblock <id> — закрыть или вернуть доступ."""
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0]
        if cmd == "/stats":
            # сводка читает историю цен, подписки и людей из SQLite — в потоке, цикл событий не ждёт
            stats_text = await asyncio.to_thread(self._stats_text)
            await self.send(chat_id, stats_text)
            return
        arg = arg.strip()
        if not arg.lstrip("-").isdigit():
            await self.send(chat_id, f"Формат: {cmd} <tg id>")
            return
        target = int(arg)
        if target in self.s.tg_allowed_ids:
            await self.send(chat_id, "Администратора заблокировать нельзя.")
            return
        ok = self.users.set_blocked(target, cmd == "/block")
        if not ok:
            await self.send(chat_id, "Такого пользователя нет в базе.")
        else:
            await self.send(chat_id, f"{target}: {'заблокирован' if cmd == '/block' else 'разблокирован'}")

    async def _phone_command(self, chat_id: int, text: str) -> None:
        """Обрабатывает /phone <id> test | allow site1,site2 | deny site1 | all | hold | on."""
        parts = text.strip().split(maxsplit=2)
        if len(parts) < 3:
            await self.send(
                chat_id,
                "Формат: <code>/phone &lt;id&gt; test | allow s1,s2 | deny s1 | all | hold | on</code>",
            )
            return

        phone_id = parts[1].strip()
        subcmd_raw = parts[2].strip()
        subparts = subcmd_raw.split(maxsplit=1)
        subcmd = subparts[0].lower()
        subargs = subparts[1].strip() if len(subparts) > 1 else ""

        all_phones = self.phones.all()
        if phone_id not in all_phones:
            await self.send(chat_id, f"⚠️ Телефон <code>{escape(phone_id)}</code> не найден в реестре.")
            return

        valid_sites = {s.name for s in self.s.sites}

        if subcmd == "test":
            from .phone_check import is_checking, run_phone_check
            if is_checking(phone_id):
                await self.send(chat_id, f"⏳ Телефон <code>{escape(phone_id)}</code> уже проверяется.")
            else:
                await self.send(chat_id, f"🔍 Запуск проверки телефона <code>{escape(phone_id)}</code>…")
                asyncio.create_task(run_phone_check(self.s, phone_id, bot=self, initiated_by_chat_id=chat_id))
            return

        if subcmd == "hold":
            self.phones.set_status(phone_id, "hold")
            await self.send(chat_id, f"❄️ Телефон <code>{escape(phone_id)}</code>: статус изменён на <b>hold</b> (заморожен).")
            return

        if subcmd in ("on", "active"):
            self.phones.set_status(phone_id, "active")
            await self.send(chat_id, f"✅ Телефон <code>{escape(phone_id)}</code>: статус изменён на <b>active</b> (в работе).")
            return

        if subcmd == "all":
            self.phones.set_sites(phone_id, allow=None, deny=[])
            await self.send(chat_id, f"🌐 Телефон <code>{escape(phone_id)}</code>: разрешены <b>все сайты</b>.")
            return

        if subcmd == "allow":
            if not subargs:
                await self.send(chat_id, "Укажите сайты: <code>/phone &lt;id&gt; allow site1,site2</code>")
                return
            sites = [s.strip() for s in subargs.split(",") if s.strip()]
            invalid = [s for s in sites if s not in valid_sites]
            if invalid:
                avail = ", ".join(sorted(valid_sites))
                await self.send(
                    chat_id,
                    f"⚠️ Неизвестные сайты: <code>{escape(', '.join(invalid))}</code>\nДоступны: {escape(avail)}",
                )
                return
            self.phones.set_sites(phone_id, allow=sites, deny=[])
            await self.send(
                chat_id,
                f"✅ Телефон <code>{escape(phone_id)}</code>: разрешены сайты: <b>{escape(', '.join(sites))}</b>",
            )
            return

        if subcmd == "deny":
            if not subargs:
                await self.send(chat_id, "Укажите сайты: <code>/phone &lt;id&gt; deny site1,site2</code>")
                return
            sites = [s.strip() for s in subargs.split(",") if s.strip()]
            invalid = [s for s in sites if s not in valid_sites]
            if invalid:
                avail = ", ".join(sorted(valid_sites))
                await self.send(
                    chat_id,
                    f"⚠️ Неизвестные сайты: <code>{escape(', '.join(invalid))}</code>\nДоступны: {escape(avail)}",
                )
                return
            self.phones.set_sites(phone_id, allow=None, deny=sites)
            await self.send(
                chat_id,
                f"🚫 Телефон <code>{escape(phone_id)}</code>: запрещены сайты: <b>{escape(', '.join(sites))}</b>",
            )
            return

        await self.send(
            chat_id,
            "Неизвестное действие. Формат: <code>/phone &lt;id&gt; test | allow s1,s2 | deny s1 | all | hold | on</code>",
        )

    async def _handle_admin_callback(self, cq: dict, data: str) -> None:
        cq_id = cq.get("id")
        msg = cq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        user_id = cq.get("from", {}).get("id")
        if chat_id is None:
            chat_id = user_id
        message_id = msg.get("message_id")

        parts = data.split(":")
        section = parts[1] if len(parts) > 1 else "home"
        param = parts[2] if len(parts) > 2 else None

        if section == "backup_now":
            if self._backup_in_progress:
                if cq_id:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id, text="⏳ Бэкап уже выполняется…")
                return
            now = time.time()
            if now - self._last_manual_backup_at < 30.0:
                rem = max(1, int(round(30.0 - (now - self._last_manual_backup_at))))
                if cq_id:
                    await self.call(
                        "answerCallbackQuery",
                        callback_query_id=cq_id,
                        text=f"Подождите {rem} с перед следующим бэкапом",
                    )
                return
            self._backup_in_progress = True
            try:
                created = await asyncio.to_thread(self.backup_now)
                self._last_manual_backup_at = time.time()
                if cq_id:
                    await self.call(
                        "answerCallbackQuery",
                        callback_query_id=cq_id,
                        text=f"Готово: создано {len(created)} файлов",
                    )
            except Exception:
                log.exception("backup_now failed")
                if cq_id:
                    await self.call(
                        "answerCallbackQuery",
                        callback_query_id=cq_id,
                        text="⚠️ Ошибка бэкапа",
                    )
            finally:
                self._backup_in_progress = False

            await self._show_admin_panel(chat_id, section="backup", message_id=message_id)
            return

        if section == "ph":
            # Callback-запросы раздела Телефоны: adm:ph или adm:ph:hold:<id> или adm:ph:on:<id> или adm:ph:test:<id>
            if len(parts) >= 4:
                action = parts[2]
                phone_id = ":".join(parts[3:])
                if action == "hold":
                    await asyncio.to_thread(self.phones.set_status, phone_id, "hold")
                    if cq_id:
                        await self.call("answerCallbackQuery", callback_query_id=cq_id, text=f"Заморожен: {phone_id}")
                elif action in ("on", "active"):
                    await asyncio.to_thread(self.phones.set_status, phone_id, "active")
                    if cq_id:
                        await self.call("answerCallbackQuery", callback_query_id=cq_id, text=f"В работе: {phone_id}")
                elif action in ("test", "re"):
                    from .phone_check import PASSES_PER_SITE, is_checking, run_phone_check
                    if is_checking(phone_id):
                        if cq_id:
                            await self.call("answerCallbackQuery", callback_query_id=cq_id, text=f"⏳ Уже проверяется: {phone_id}")
                    else:
                        if cq_id:
                            await self.call("answerCallbackQuery", callback_query_id=cq_id, text=f"🔍 Запуск проверки: {phone_id}")
                        asyncio.create_task(
                            run_phone_check(
                                self.s, phone_id, bot=self, initiated_by_chat_id=chat_id,
                                per_site=1 if action == "re" else PASSES_PER_SITE,
                            )
                        )
            elif cq_id:
                try:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id)
                except Exception:
                    pass
            await self._show_admin_panel(chat_id, section="ph", message_id=message_id)
            return

        if cq_id:
            try:
                await self.call("answerCallbackQuery", callback_query_id=cq_id)
            except Exception:
                pass

        await self._show_admin_panel(chat_id, section=section, param=param, message_id=message_id)

    async def _show_admin_panel(
        self,
        chat_id: int,
        section: str = "home",
        param: str | None = None,
        message_id: int | None = None,
    ) -> None:
        text, reply_markup = await self._render_admin_panel(section, param)
        if message_id is not None:
            try:
                await self.call(
                    "editMessageText",
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=reply_markup,
                )
            except Exception as e:
                err_str = str(e).lower()
                if "not modified" in err_str:
                    pass
                else:
                    log.warning("admin editMessageText failed: %s", e)
        else:
            await self.send(chat_id, text, reply_markup=reply_markup)

    async def _render_admin_panel(
        self,
        section: str,
        param: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if section == "home":
            return admin_panel.build_home(), admin_panel.make_home_keyboard()

        period = param or "24h"
        keyboard = admin_panel.make_section_keyboard(section, period=period)
        try:
            if section == "over":
                ctx = await asyncio.to_thread(self._collect_overview_data)
                text = admin_panel.build_overview(ctx)
            elif section == "parse":
                ctx = await asyncio.to_thread(self._collect_parse_data, period)
                text = admin_panel.build_parse(ctx, period=period)
            elif section == "health":
                from .health import build_health_text, collect_health
                if self.metrics is None:
                    text = "🩺 <b>Здоровье сайтов</b>\n\nМетрики не включены"
                else:
                    names = [x.name for x in self.s.sites if x.enabled and x.source == "browser"]
                    health = await asyncio.to_thread(
                        collect_health, self.metrics, time.time() - 86400, 5, {x.name for x in self.s.sites}
                    )
                    text = build_health_text(health, names)
            elif section == "ord":
                text = admin_panel.build_phone_order({"settings": self.s})
            elif section == "users":
                ctx = await asyncio.to_thread(self._collect_users_data)
                text = admin_panel.build_users(ctx)
            elif section == "db":
                ctx = await asyncio.to_thread(self._collect_db_data)
                text = admin_panel.build_db(ctx)
            elif section == "tickets":
                ctx = await asyncio.to_thread(self._collect_tickets_data)
                text = admin_panel.build_tickets(ctx)
            elif section == "subs":
                ctx = await asyncio.to_thread(self._collect_subs_data)
                text = admin_panel.build_subs(ctx)
            elif section == "backup":
                ctx = await asyncio.to_thread(self._collect_backup_data)
                text = admin_panel.build_backups(ctx)
            elif section == "ph":
                ctx = await asyncio.to_thread(self._collect_phones_data)
                text = admin_panel.build_phones(ctx)
                keyboard = admin_panel.make_phones_keyboard(ctx.get("phones", []))
            elif section == "forecast":
                ctx = await asyncio.to_thread(self._collect_forecast_data)
                text = admin_panel.build_forecast(ctx)
            else:
                text = admin_panel.build_home()
                keyboard = admin_panel.make_home_keyboard()
        except Exception:
            log.exception("admin section %s error", section)
            headers = {
                "over": "📊 <b>Обзор</b>",
                "parse": "🌐 <b>Парсинг</b>",
                "ord": "🧭 <b>Порядок телефонов</b>",
                "health": "🩺 <b>Здоровье сайтов</b>",
                "users": "👥 <b>Пользователи</b>",
                "db": "🗄 <b>База</b>",
                "tickets": "🎫 <b>Билеты</b>",
                "subs": "🔔 <b>Подписки</b>",
                "backup": "🛟 <b>Бэкапы</b>",
                "ph": "📱 <b>Телефоны</b>",
                "forecast": "🔮 <b>Прогноз</b>",
            }
            title = headers.get(section, "🛠 <b>Панель разработчика</b>")
            text = f"{title}\n\n⚠️ данные недоступны"

        return text, keyboard

    def _collect_phones_data(self) -> dict[str, Any]:
        if not hasattr(self, "phones") or self.phones is None:
            return {"phones": []}
        all_p = self.phones.all()

        def sort_key(item: tuple[str, dict[str, Any]]) -> Any:
            fs = item[1].get("first_seen")
            if isinstance(fs, (int, float)):
                return (0, float(fs))
            return (1, str(fs or ""))

        sorted_p = [v for _, v in sorted(all_p.items(), key=sort_key)]
        return {"phones": sorted_p}

    def _collect_overview_data(self) -> dict[str, Any]:
        now = time.time()
        uptime = now - self.started_at
        git_ver = admin_panel.get_git_commit(Path(__file__).resolve().parents[2])
        u_tot = self.users.count() if self.users else 0
        u_24 = self.users.count_active_since(now - 86400) if self.users else 0
        u_7d = self.users.count_active_since(now - 7 * 86400) if self.users else 0
        u_new = self.users.count_since_created(now - 86400) if self.users else 0
        st = self.users.stats() if self.users else {}
        s_user = st.get("today", 0)

        bg_pairs = None
        bg_routes = None
        if self.s.bg_collect:
            done = self.bg_collector.done_today if self.bg_collector else 0
            bg_info = f"{done} из {self.s.bg_collect_max_per_day}"
            bg_pairs = self.bg_collector.active_pairs_count if self.bg_collector else 0
            bg_routes = self.bg_collector.distinct_routes_count if self.bg_collector else 0
        else:
            bg_info = "выключен"

        active_subs = 0
        if self.subs:
            s_stats = self.subs.table_stats()
            active_subs = s_stats.get("active_subscriptions", 0)

        busy_cnt = len(self.busy)
        last_b = self.last_backup_at

        search_queue = {
            "active": self._active_searches,
            "capacity": self.s.max_parallel_searches,
            "waiting": {},
        }

        state_mb = 0.0
        try:
            if self.s.storage_dir.exists():
                size_b = sum(f.stat().st_size for f in self.s.storage_dir.rglob("*") if f.is_file())
                state_mb = size_b / (1024 * 1024)
        except Exception:
            pass

        return {
            "uptime_seconds": uptime,
            "git_version": git_ver,
            "users_total": u_tot,
            "users_active_24h": u_24,
            "users_active_7d": u_7d,
            "users_new_24h": u_new,
            "searches_today": s_user,
            "bg_searches": bg_info,
            "bg_active_pairs": bg_pairs,
            "bg_routes": bg_routes,
            "active_subs": active_subs,
            "busy_searches": busy_cnt,
            "last_backup_at": last_b,
            "now": now,
            "state_size_mb": state_mb,
            "search_queue": search_queue,
        }

    def _collect_parse_data(self, period: str = "24h") -> dict[str, Any]:
        if self.metrics is None:
            return {
                "summary": None,
                "counts_by_source": {},
                "recent_errors": [],
                "devices_summary": {},
                "site_devices_summary": {},
            }
        now = time.time()
        since_ts = now - (7 * 86400.0 if period == "7d" else 86400.0)
        summary = self.metrics.summary(since_ts)
        counts = self.metrics.counts_by_source(since_ts)
        errors = self.metrics.recent_errors(limit=5, since_ts=since_ts)
        devices_summary = self.metrics.summary_by_device(since_ts)
        site_devices_summary = self.metrics.summary_by_site_device(since_ts)
        parser_statuses = {}
        try:
            from .parser_watch import get_parser_statuses
            parser_statuses = get_parser_statuses(self.metrics, self.s, now=now)
        except Exception:
            log.exception("ошибка сбора parser_statuses")
        return {
            "summary": summary,
            "counts_by_source": counts,
            "recent_errors": errors,
            "devices_summary": devices_summary,
            "site_devices_summary": site_devices_summary,
            "parser_statuses": parser_statuses,
            "settings": self.s,
            **self._sub_prefilter_ctx(since_ts),
        }

    def _sub_prefilter_ctx(self, since_ts: float) -> dict[str, Any]:
        """Строка предфильтра подписок для «Парсинга»; без предфильтра — ничего, раздел как был."""
        pf = getattr(self, "sub_prefilter", None)
        if pf is None:
            return {}
        try:
            return {"sub_prefilter_line": pf.admin_line(since_ts)}
        except Exception:
            log.exception("ошибка строки предфильтра подписок")
            return {}

    def _collect_users_data(self) -> dict[str, Any]:
        now = time.time()
        st = self.users.stats() if self.users else {}
        u_tot = st.get("users", 0)
        blocked = st.get("blocked", 0)
        searches = st.get("searches", 0)
        new_24 = self.users.count_since_created(now - 86400) if self.users else 0
        new_7d = self.users.count_since_created(now - 7 * 86400) if self.users else 0
        act_24 = self.users.count_active_since(now - 86400) if self.users else 0
        act_7d = self.users.count_active_since(now - 7 * 86400) if self.users else 0
        top = self.users.top_searchers(limit=5) if self.users else []
        recent = self.users.recent(limit=5) if self.users else []
        return {
            "total": u_tot,
            "blocked": blocked,
            "searches": searches,
            "new_24h": new_24,
            "new_7d": new_7d,
            "active_24h": act_24,
            "active_7d": act_7d,
            "top_searchers": top,
            "recent_users": recent,
        }

    def _collect_db_data(self) -> dict[str, Any]:
        db_files = []
        if self.s.storage_dir.exists():
            for p in sorted(self.s.storage_dir.glob("*.sqlite")):
                if p.is_file():
                    db_files.append({"name": p.name, "size_mb": p.stat().st_size / (1024 * 1024)})

        h_stats = self.history.table_stats() if self.history else {}
        s_stats = self.subs.table_stats() if self.subs else {}
        u_cnt = self.users.count() if self.users else 0

        m_cnt = 0
        if self.metrics:
            try:
                with self.metrics._connect() as db:
                    row = db.execute("SELECT COUNT(*) FROM site_runs").fetchone()
                    m_cnt = int(row[0]) if row else 0
            except Exception:
                m_cnt = 0

        now = time.time()
        growth_24 = self.history.rows_since(now - 86400) if self.history else 0

        ph_path = db_path(self.s.storage_dir, "history")
        total_ph = h_stats.get("price_history", 0)
        growth_mb = 0.0
        if total_ph > 0 and ph_path.exists():
            try:
                avg_row = ph_path.stat().st_size / total_ph
                growth_mb = (avg_row * growth_24) / (1024 * 1024)
            except Exception:
                growth_mb = 0.0

        disk_free_gb = 0.0
        try:
            _, _, free = shutil.disk_usage(self.s.storage_dir)
            disk_free_gb = free / (1024 ** 3)
        except Exception:
            pass

        return {
            "db_files": db_files,
            "history_stats": h_stats,
            "subscriptions_stats": s_stats,
            "users_count": u_cnt,
            "metrics_runs_count": m_cnt,
            "history_growth_24h": growth_24,
            "growth_mb_day": growth_mb,
            "disk_free_gb": disk_free_gb,
        }

    def _collect_tickets_data(self) -> dict[str, Any]:
        now = time.time()
        t_overview = self.history.tickets_overview(days=7, now=now) if self.history else {}
        pop_routes = self.history.popular_routes(limit=5, days=7, now=now) if self.history else []
        routes_list = []
        for orig, dest, count in pop_routes:
            min_p = self.history.route_min_price(orig, dest, days=7, now=now)
            routes_list.append({"origin": orig, "destination": dest, "count": count, "min_price": min_p})

        sites = self.history.site_share(days=7, now=now) if self.history else []
        fc = self._collect_forecast_data().get("forecast")

        bg_pairs = None
        bg_routes = None
        bg_done = None
        if self.s.bg_collect:
            done = self.bg_collector.done_today if self.bg_collector else 0
            bg_done = f"{done} из {self.s.bg_collect_max_per_day}"
            bg_pairs = self.bg_collector.active_pairs_count if self.bg_collector else 0
            bg_routes = self.bg_collector.distinct_routes_count if self.bg_collector else 0

        return {
            "routes_count": t_overview.get("routes_count", 0),
            "searches_count": t_overview.get("searches_count", 0),
            "avg_days_to_departure": t_overview.get("avg_days_to_departure"),
            "popular_routes": routes_list,
            "baggage": {
                "with": t_overview.get("baggage_with", 0),
                "without": t_overview.get("baggage_without", 0),
                "unknown": t_overview.get("baggage_unknown", 0),
                "total": t_overview.get("baggage_total", 0),
            },
            "site_share": sites,
            "forecast": fc,
            "bg_active_pairs": bg_pairs,
            "bg_routes": bg_routes,
            "bg_done": bg_done,
        }

    def _collect_forecast_data(self) -> dict[str, Any]:
        fc = None
        if self.s.forecast_enabled:
            try:
                fc = forecast.load_report(self.s.forecast_dir)
                if fc is None and self.history:
                    departed = self.history.count_departed_flights()
                    fc = {
                        "trained_at": None,
                        "train_rows": 0,
                        "test_rows": 0,
                        "routes_count": 0,
                        "departed_flights_count": departed,
                        "verdict": "рано: нужно ещё 500 ответов",
                        "metrics": None,
                    }
            except Exception:
                fc = None
        return {"forecast": fc}

    def _collect_subs_data(self) -> dict[str, Any]:
        now = time.time()
        today_d = (
            self.dialog.today()
            if hasattr(self, "dialog") and hasattr(self.dialog, "today") and callable(self.dialog.today)
            else date.today()
        )
        r_stats = self.subs.route_stats(limit=5) if self.subs else {}
        ov = self.subs.overdue_stats(now, today_d) if self.subs else {}
        reasons = self.subs.notification_reason_counts(now - 7 * 86400) if self.subs else {}
        n_24 = self.subs.notifications_since(now - 86400) if self.subs else 0

        return {
            "active_count": r_stats.get("active_count", ov.get("active", 0)),
            "groups_count": r_stats.get("groups_count", 0),
            "top_routes": r_stats.get("top_routes", []),
            "overdue": ov,
            "reasons": reasons,
            "notifications_24h": n_24,
        }

    def _collect_backup_data(self) -> dict[str, Any]:
        backups = list_backups(self.s.backup_dir)
        return {
            "keep": self.s.backup_keep,
            "hour": self.s.backup_hour,
            "backups": backups,
        }

    async def handle_callback(self, cq: dict):
        user_id = cq.get("from", {}).get("id")
        data = cq.get("data", "")
        cq_id = cq.get("id")

        if data.startswith("adm:"):
            if user_id not in self.s.tg_allowed_ids:
                if cq_id:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id, text="Нет доступа")
                return
            await self._handle_admin_callback(cq, data)
            return

        msg = cq.get("message") or {}
        if await self._new_person_over_limit(cq.get("from", {}), msg.get("chat")):
            if cq_id:
                await self.call("answerCallbackQuery", callback_query_id=cq_id, text=NEW_PEOPLE_FULL_TEXT)
            return
        if not self._admit(cq.get("from", {}), msg.get("chat")):
            return
        chat_id = msg.get("chat", {}).get("id")
        if chat_id is None:
            chat_id = user_id
        message_id = msg.get("message_id")

        if data.startswith("hist:"):
            now = time.time()
            if now - self._hist_times.get(chat_id, 0.0) < 5.0:
                await self.call("answerCallbackQuery", callback_query_id=cq_id, text="Секунду…")
                return
            self._hist_times[chat_id] = now

        answered = False
        try:
            actions = self.dialog.on_callback(chat_id, data)
            self._save_chat_state(chat_id)
            answer_text = None
            for item in actions:
                if isinstance(item, Reply) and item.answer:
                    answer_text = item.answer
                    break

            try:
                if answer_text:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id, text=answer_text)
                else:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id)
            except Exception as e:
                # без ответа кнопка погаснет сама, а действие важнее: «Искать» уже выставил SEARCHING
                log.warning("answerCallbackQuery не прошёл, выполняю действие без ответа: %s", e)
            answered = True  # попытка ответа была, повторять в finally незачем

            await self._process_actions(chat_id, actions, message_id=message_id)
        finally:
            self._save_chat_state(chat_id)
            if not answered:
                try:
                    await self.call("answerCallbackQuery", callback_query_id=cq_id)
                except Exception:
                    pass

    def _record_metrics(self, source: str, results: Any) -> None:
        if self.metrics is None or not results:
            return
        try:
            self.metrics.record_results(source, results)
        except Exception:
            log.exception("ошибка записи метрик")

    def _find_last_backup_time(self) -> float | None:
        try:
            if not self.s.backup_dir.exists():
                return None
            files = [p for p in self.s.backup_dir.glob("*.sqlite.gz") if p.is_file()]
            if not files:
                return None
            return max(p.stat().st_mtime for p in files)
        except Exception:
            return None

    def _should_run_daily_backup(self, now: datetime | None = None) -> bool:
        dt = now if now is not None else datetime.now()
        if dt.hour < self.s.backup_hour:
            return False
        today_cutoff = dt.replace(hour=self.s.backup_hour, minute=0, second=0, microsecond=0).timestamp()
        last_time = self._find_last_backup_time()
        if last_time is not None and last_time >= today_cutoff:
            return False
        return True

    def backup_now(self) -> list[Path]:
        """Создаёт бэкап всех баз SQLite сейчас."""
        files = backup_all(self.s.storage_dir, self.s.backup_dir, self.s.backup_keep)
        self.last_backup_at = self._find_last_backup_time()
        return files

    def _is_idle(self) -> bool:
        return not self.busy and self._active_searches == 0

    async def _bg_search(self, q: Query):
        async with self._bg_sem:
            results = await _search_call(
                search,
                q,
                self.s,
                priority=2,
                samples_dir=self.s.storage_dir / "samples",
                fresh_cache=getattr(self, "fresh_cache", None),
                fresh_max_age=0.0,
            )
        self._record_metrics("bg", results)
        return results

    async def _scheduler_search(self, q):
        # телефоны общие: фоновый опрос стоит в той же очереди, что и поиски людей
        self._active_searches += 1
        try:
            async with self._bg_sem:
                results = await _search_call(
                    search,
                    q,
                    self.s,
                    priority=1,
                    samples_dir=self.s.storage_dir / "samples",
                    fresh_cache=getattr(self, "fresh_cache", None),
                    fresh_max_age=0.0,
                )
        finally:
            self._active_searches -= 1
        self._record_metrics("sub", results)
        return results

    async def _scheduler_notify(self, chat_id: int, text: str, reply_markup: dict | None) -> None:
        await self.send(chat_id, text, reply_markup=reply_markup)

    async def _notify_admins(self, text: str, reply_markup: dict | None = None) -> None:
        """Отправляет сообщение всем администраторам из tg_allowed_ids."""
        if not self.s.tg_allowed_ids:
            return
        for admin_id in self.s.tg_allowed_ids:
            try:
                await self.send(admin_id, text, reply_markup=reply_markup)
            except Exception:
                log.exception("ошибка отправки сообщения администратору %s", admin_id)

    async def _fetch_hub_devices(self) -> list[dict[str, Any]]:
        """Запрашивает список устройств из хаба GET /api/devices."""
        url = self.s.droidhub_url.strip().rstrip("/") + "/api/devices"
        headers = {}
        if self.s.droidhub_token:
            headers["Authorization"] = f"Bearer {self.s.droidhub_token.strip()}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            data = resp.json()
            if not isinstance(data, list):
                raise ValueError("Ответ /api/devices не является списком")
            return data

    async def _check_hub_devices_once(self) -> list[Any]:
        """Один шаг опроса хаба и обновления реестра. Не падает при ошибках."""
        try:
            devices = await self._fetch_hub_devices()
            self._phones_fail_count = 0
            if not isinstance(devices, list):
                return []
            new_devs = await asyncio.to_thread(self.phones.refresh, devices)
            for dev in new_devs:
                await self._notify_new_phone(dev)
            return new_devs
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._phones_fail_count += 1
            if self._phones_fail_count == 1 or self._phones_fail_count % 5 == 0:
                log.warning("Ошибка опроса хаба телефонов (попытка %d): %s", self._phones_fail_count, e)
            return []

    async def _phones_refresh_loop(self) -> None:
        """Периодическое автообнаружение телефонов из хаба."""
        interval = max(5.0, float(getattr(self.s, "phones_refresh_seconds", 60)))
        while True:
            try:
                await self._check_hub_devices_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(interval)

    async def _notify_new_phone(self, dev: Any) -> None:
        """Оповещает администраторов о новом телефоне в хабе."""
        dev_id = getattr(dev, "id", None) or (dev.get("id") if isinstance(dev, dict) else str(dev))
        name = getattr(dev, "name", None) or (dev.get("name") if isinstance(dev, dict) else dev_id)
        status = getattr(dev, "status", None) or (dev.get("status") if isinstance(dev, dict) else "active")

        safe_name = escape(str(name))
        safe_id = escape(str(dev_id))

        if status == "new":
            p_info = self.phones.get(dev_id) or {} if hasattr(self, "phones") and self.phones else {}
            batt = p_info.get("battery")
            charging = p_info.get("charging", False)
            ch_str = " ⚡" if charging else ""
            batt_str = f"{batt}%{ch_str}" if batt is not None else "—"
            msg = (
                f"📱 Обнаружен телефон {safe_name} ({safe_id}, батарея {batt_str}); "
                f"откройте /admin → 📱 Телефоны и нажмите «🔍 Проверить»"
            )
            reply_markup = {
                "inline_keyboard": [
                    [
                        {"text": f"🔍 Проверить {safe_name}", "callback_data": f"adm:ph:test:{safe_id}"},
                        {"text": "📱 Телефоны", "callback_data": "adm:ph"},
                    ]
                ]
            }
        else:
            status_text = "взят в работу" if status == "active" else "заморожен (ожидает одобрения)"
            msg = (
                f"📱 Новый телефон в хабе: {safe_name} ({safe_id}). "
                f"Статус: {status_text}…\n\n"
                f"Управление: /admin → «Телефоны» (кнопки в панели) или команда <code>/phone {safe_id} hold|on|all|allow|deny</code>"
            )
            reply_markup = {
                "inline_keyboard": [
                    [
                        {"text": "📱 Телефоны в панели", "callback_data": "adm:ph"},
                    ]
                ]
            }
        await self._notify_admins(msg, reply_markup=reply_markup)

    async def _maintenance_loop(self, tick_seconds: float = 300.0) -> None:
        """Отмечает, что бот жив (для учёта пропусков), и раз в сутки сворачивает и чистит историю цен."""
        last_prune = 0.0
        while True:
            try:
                await asyncio.to_thread(self.history.record_heartbeat)
                if time.time() - last_prune >= 86400:
                    await asyncio.to_thread(self.history.rebuild_route_daily)
                    await asyncio.to_thread(self.history.prune)
                    if self.metrics is not None:
                        await asyncio.to_thread(self.metrics.prune)
                    last_prune = time.time()

                if self._should_run_daily_backup():
                    try:
                        await asyncio.to_thread(self.backup_now)
                    except Exception:
                        log.exception("ошибка ежедневного бэкапа")

                if self.s.forecast_enabled and self.history:
                    if self._should_run_forecast_training():
                        try:
                            await asyncio.to_thread(
                                forecast.train_and_eval,
                                self.history,
                                self.s.forecast_dir,
                            )
                            self._last_forecast_train = time.time()
                        except Exception:
                            log.exception("ошибка обучения модели прогноза")

                if self.s.parser_watch_enabled and self.metrics is not None:
                    if time.time() - getattr(self, "_last_health_check", 0.0) >= 300:
                        self._last_health_check = time.time()
                        try:
                            from .health import check_health_alerts
                            for alert_text in await asyncio.to_thread(
                                check_health_alerts, self.metrics, None, float(self.s.parser_watch_cooldown_hours),
                                {x.name for x in self.s.sites},
                            ):
                                await self._notify_admins(alert_text)
                        except Exception:
                            log.exception("ошибка проверки здоровья сайтов")
                    if time.time() - self._last_parser_watch >= 1800:
                        try:
                            from .parser_watch import check_parser_watch
                            alerts = await asyncio.to_thread(
                                check_parser_watch,
                                self.metrics,
                                self.s,
                            )
                            for alert_text in alerts:
                                await self._notify_admins(alert_text)
                            self._last_parser_watch = time.time()
                        except Exception:
                            log.exception("ошибка проверки парсеров в parser_watch")

                if getattr(self.s, "soft_allow_enabled", True):
                    if time.time() - getattr(self, "_last_soft_allow", 0.0) >= 1800:
                        self._last_soft_allow = time.time()
                        try:
                            from .phone_check import probe_denied_pairs

                            async def _run_soft_allow() -> None:
                                try:
                                    await probe_denied_pairs(self.s, bot=self)
                                except Exception:
                                    log.exception("ошибка мягкого sites_allow")

                            asyncio.create_task(_run_soft_allow())
                        except Exception:
                            log.exception("ошибка запуска фоновой проверки мягкого sites_allow")

                if getattr(self.s, "trial_stage", True) and self.metrics is not None:
                    if time.time() - getattr(self, "_last_trial_check", 0.0) >= 86400:
                        self._last_trial_check = time.time()
                        try:
                            from .stage import trial_ready, trial_stats

                            async def _run_trial_check() -> None:
                                try:
                                    trial_sites = [
                                        s for s in self.s.sites
                                        if getattr(s, "stage", "live") == "trial"
                                    ]
                                    now_ts = time.time()
                                    for s_cfg in trial_sites:
                                        try:
                                            last_notif = getattr(self, "_trial_notified", {}).get(s_cfg.name, 0.0)
                                            if now_ts - last_notif < 86400:
                                                continue
                                            ready = await asyncio.to_thread(
                                                trial_ready, s_cfg.name, self.metrics, now_ts
                                            )
                                            if ready:
                                                st = await asyncio.to_thread(
                                                    trial_stats, s_cfg.name, self.metrics, now_ts
                                                )
                                                runs = st.get("runs", 0)
                                                ok_share = st.get("ok_share", 0.0)
                                                ok_pct = round(ok_share * 100)
                                                msg = f"сайт {s_cfg.name} готов к переводу в live ({runs} запусков, ok {ok_pct}%)"
                                                await self._notify_admins(msg)
                                                if not hasattr(self, "_trial_notified"):
                                                    self._trial_notified = {}
                                                self._trial_notified[s_cfg.name] = now_ts
                                        except Exception:
                                            log.exception("ошибка проверки trial-сайта %s", s_cfg.name)
                                except Exception:
                                    log.exception("ошибка проверки trial-сайтов")

                            asyncio.create_task(_run_trial_check())
                        except Exception:
                            log.exception("ошибка запуска фоновой проверки trial-сайтов")

                if getattr(self.s, "stop_calibrate", True) and self.metrics is not None:
                    if time.time() - getattr(self, "_last_stop_calibrate", 0.0) >= 86400:
                        self._last_stop_calibrate = time.time()
                        try:
                            from .stop_calibrate import calibrate_all, write_rules

                            def _do_stop_calibrate() -> None:
                                res = calibrate_all(self.metrics, days=7)
                                if res:
                                    write_rules(self.s.storage_dir / "stop_rules.json", res)

                            async def _run_stop_calibrate() -> None:
                                try:
                                    await asyncio.to_thread(_do_stop_calibrate)
                                except Exception:
                                    log.exception("ошибка фоновой калибровки правил остановки")

                            asyncio.create_task(_run_stop_calibrate())
                        except Exception:
                            log.exception("ошибка запуска фонового пересчёта stop_calibrate")

                if time.time() - self._last_samples_check >= 7 * 86400:
                    try:
                        samples_dir = self.s.storage_dir / "samples"
                        if samples_dir.exists():
                            from .samples import check_samples_with_cooldown
                            failures = await asyncio.to_thread(
                                check_samples_with_cooldown,
                                samples_dir,
                                self.metrics,
                                cooldown_hours=float(self.s.parser_watch_cooldown_hours),
                            )
                            for fail_msg in failures:
                                await self._notify_admins(fail_msg)
                        self._last_samples_check = time.time()
                    except Exception:
                        log.exception("ошибка еженедельной проверки образцов")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("обслуживание истории цен")
            await asyncio.sleep(tick_seconds)

    def _should_run_forecast_training(self) -> bool:
        if not self.s.forecast_enabled or not self.history:
            return False
        retrain_seconds = self.s.forecast_retrain_days * 86400.0
        now = time.time()
        if self._last_forecast_train > 0:
            return (now - self._last_forecast_train) >= retrain_seconds

        report_path = self.s.forecast_dir / "report.json"
        if not report_path.exists():
            return True
        try:
            mtime = report_path.stat().st_mtime
            if (now - mtime) >= retrain_seconds:
                return True
            self._last_forecast_train = mtime
            return False
        except Exception:
            return True

    async def run(self):
        offset = 0
        log.info("bot started")
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        if self.s.droidhub_url and self.s.droidhub_token:
            self._phones_task = asyncio.create_task(self._phones_refresh_loop())
        if self.subs is not None:
            trial_sites = set()
            try:
                if getattr(self.s, "trial_stage", True):
                    trial_sites = {
                        s.name for s in getattr(self.s, "sites", [])
                        if getattr(s, "stage", "live") == "trial"
                    }
            except Exception as e:
                log.warning("Ошибка вычисления trial_sites для Scheduler: %s", e)
            # КТ6, работа 1: SUB_NOTIFY_MIN_PCT > 0 — свои правила, иначе Scheduler берёт NotifyRules() сам
            notify_min_pct = getattr(self.s, "sub_notify_min_pct", 0.0)
            rules_kw = {"rules": NotifyRules(min_pct=notify_min_pct)} if notify_min_pct > 0 else {}
            scheduler = Scheduler(
                self.subs,
                self._scheduler_search,
                self._scheduler_notify,
                history=self.history,
                trial_sites=trial_sites,
                prefilter=getattr(self, "sub_prefilter", None),
                **rules_kw,
            )
            self._scheduler_task = asyncio.create_task(scheduler.run_forever())
        if self.s.bg_collect:
            if self.bg_collector is None:
                self.bg_collector = BackgroundCollector(
                    history=self.history,
                    search_fn=self._bg_search,
                    is_idle=self._is_idle,
                    settings=self.s,
                )
            self._bg_task = asyncio.create_task(self.bg_collector.run_forever())
        while True:
            try:
                updates = await self.call(
                    "getUpdates",
                    offset=offset,
                    timeout=50,
                    allowed_updates=["message", "callback_query"],
                )
            except Exception:
                log.exception("getUpdates")
                await asyncio.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                if "message" in u:
                    asyncio.create_task(self.handle(u["message"]))
                elif "callback_query" in u:
                    asyncio.create_task(self.handle_callback(u["callback_query"]))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # httpx на уровне INFO пишет полный URL запроса, а в нём токен бота
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(Bot(load_settings()).run())


if __name__ == "__main__":
    main()
