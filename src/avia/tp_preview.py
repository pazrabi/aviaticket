"""Предварительные цены из кэша Aviasales в сообщении ожидания живого поиска (П32, флаг TP_PREVIEW).

В режиме TP_PREVIEW_FRESH_ONLY используется только get_latest_prices с известным found_at.
При FORECAST_TP=1 подходящие наблюдения отдельно сохраняются для обучения за 48 часов.
Цена не переносится в живую выдачу. Если возраст нельзя установить, подсказку пропускаем.

Вместе со стартом живого поиска — отдельная задача: запрос prices_for_dates (Travelpayouts Data API,
fetch_travelpayouts владельца) по тому же маршруту, дате, взрослым и валюте. Цены пришли не позже
TP_PREVIEW_TIMEOUT — под шапкой сообщения ожидания одна строка: минимум кэша после фильтров человека, авиакомпания,
время вылета и пометка, что это кэш. Позже, пусто, ошибка (401, нет сети и т. п.) — строки нет, причина в лог;
поиск кэш не ждёт. В конце поиска задача снимается (stop_preview).

Цены кэша — только в этой строке: в карточку, снимок выдачи, историю цен и метрики сайтов они не идут.
Кэш не подтверждает наличие багажа. При явном фильтре подсказку пропускаем.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Protocol

import httpx

from . import tp_collect, tp_recent
from .criteria import SearchCriteria
from .filters import apply_criteria
from .formatting import money
from .models import Offer, Query, SiteResult
from .parsers import travelpayouts

log = logging.getLogger("avia.tp_preview")

PREVIEW_NOTE = "по кэшу Aviasales, цена может отличаться · данные за последние 48 ч"
# сколько самых дешёвых билетов просить у кэша: фильтры человека могут отбросить первые
PREVIEW_LIMIT = 30
# сколько ждать снятую задачу кэша в конце поиска: дольше — только лог, конец поиска не держим
STOP_WAIT_SECONDS = 2.0


class PreviewTarget(Protocol):
    """Сообщение ожидания (bot.WaitMessageUpdater): показывает строку под шапкой."""

    async def show_preview(self, line: str, *, valid_until: float | None = None) -> bool: ...


@dataclass(frozen=True)
class Preview:
    """Строка кэша, которую увидел человек."""

    seconds: float  # от старта поиска до показа (searches.preview_seconds)
    min_price: float  # минимум в строке (searches.preview_min_price)


def preview_enabled(settings: Any) -> bool:
    """Предпросмотр включён: TP_PREVIEW=1 и есть TP_TOKEN. Без токена запросов нет."""
    return bool(getattr(settings, "tp_preview", False)) and bool(getattr(settings, "tp_token", ""))


def missing_token(settings: Any) -> bool:
    """TP_PREVIEW=1, а TP_TOKEN пуст — одна строка в лог при старте бота."""
    return bool(getattr(settings, "tp_preview", False)) and not getattr(settings, "tp_token", "")


def _one_leg_view(offers: Sequence[Offer], q: Query) -> list[Offer]:
    """Старые ответы без разбивки содержат суммарную длительность поездки."""
    return [replace(o, duration=None) if q.return_date and o.back is None else o for o in offers]


def cheapest(offers: Sequence[Offer], q: Query, criteria: SearchCriteria) -> Offer | None:
    """Самый дешёвый билет кэша после фильтров человека (apply_criteria, как в карточке); None — не осталось."""
    if not offers:
        return None
    kept, _ = apply_criteria([SiteResult(offers[0].site, True, _one_leg_view(offers, q))], criteria)
    priced = [o for r in kept for o in r.offers if o.price > 0 and o.currency == q.currency]
    return min(priced, key=lambda o: o.price, default=None)


def preview_line(offer: Offer) -> str:
    """Строка под шапкой: «⚡ Предварительно: от 6 900 ₽ · DP · вылет 23:40 (по кэшу Aviasales, …)»."""
    parts = [f"от {money(offer.price, offer.currency)}"]
    if offer.airline:
        parts.append(escape(offer.airline))
    if offer.depart_time:
        parts.append(f"вылет {escape(offer.depart_time)}")
    return f"⚡ Предварительно: {' · '.join(parts)} <i>({PREVIEW_NOTE})</i>"


async def run_preview(
    target: PreviewTarget,
    q: Query,
    criteria: SearchCriteria,
    settings: Any,
    t_search0: float,
    chat_id: int,
) -> Preview | None:
    """Задача предпросмотра: кэш → строка в сообщении ожидания. Ошибки — в лог, наружу не идут."""
    timeout = float(getattr(settings, "tp_preview_timeout", 3.0))
    if getattr(settings, "tp_preview_fresh_only", False):
        # Один код на одну попытку. Для подсчёта доли показов не нужны маршрут, цена и chat_id.
        outcome = "error"
        try:
            # В этом методе нет достоверных данных для фильтров и тарифа на группу.
            if (not tp_recent.supported(q) or not criteria.is_default()
                    or getattr(target, "baggage_mode", "any") != "any"):
                outcome = "unsupported"
                return None
            items = await tp_collect.fetch_latest(settings, q, timeout)
            if items is None:
                outcome = "backoff"
                return None
            tp_collect.record_preview(settings, items)
            hint = tp_recent.freshest_price(items, datetime.now(timezone.utc))
            if hint is None:
                outcome = "not_fresh" if items else "no_match"
                return None
            stamp = hint.found_at.astimezone(timezone(timedelta(hours=3))).strftime("%H:%M:%S")
            line = (f"⚡ Ориентир от {money(hint.price, 'RUB')} · найдено в {stamp} МСК "
                    "<i>(кэш Авиасейлс, цена может измениться)</i>")
            if not await target.show_preview(line, valid_until=hint.deadline(tp_recent.PREVIEW_AGE).timestamp()):
                outcome = "not_shown"
                return None
            outcome = "shown"
            return Preview(seconds=time.monotonic() - t_search0, min_price=float(hint.price))
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except (asyncio.TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
            return None
        except httpx.HTTPStatusError as exc:
            outcome = f"http_{exc.response.status_code}"
            return None
        except (httpx.HTTPError, RuntimeError, ValueError, OSError):
            return None
        finally:
            log.info("tp_preview mode=fresh outcome=%s", outcome)
    if getattr(target, "baggage_mode", "any") != "any":
        return None
    try:
        offers = await asyncio.wait_for(
            travelpayouts.fetch_travelpayouts(q, settings.tp_token, settings.tp_marker, limit=PREVIEW_LIMIT),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        log.info("кэш Aviasales не ответил за %.1f с, chat_id=%s: строки предпросмотра нет", timeout, chat_id)
        return None
    except (httpx.HTTPError, RuntimeError, ValueError, OSError) as e:
        log.warning("кэш Aviasales: %s, пропускаем предварительную цену", type(e).__name__)
        return None
    best = cheapest(offers, q, criteria)
    if best is None:
        where = "после фильтров " if offers else ""
        log.info("в кэше Aviasales %sбилетов нет, chat_id=%s: строки предпросмотра нет", where, chat_id)
        return None
    if not await target.show_preview(preview_line(best)):
        log.info("строка кэша Aviasales не показана, chat_id=%s", chat_id)
        return None
    preview = Preview(seconds=time.monotonic() - t_search0, min_price=float(best.price))
    log.info("строка кэша Aviasales, chat_id=%s: %.1f с, от %s", chat_id, preview.seconds, best.price)
    return preview


async def stop_preview(task: asyncio.Task | None) -> Preview | None:
    """Конец поиска: снимает задачу кэша, если она ещё идёт, и отдаёт показанную строку (None — не было)."""
    if task is None:
        return None
    if not task.done():
        task.cancel()
        await asyncio.wait([task], timeout=STOP_WAIT_SECONDS)
    if not task.done():
        log.warning("задача кэша Aviasales не снялась за %.0f с", STOP_WAIT_SECONDS)
        return None
    if task.cancelled():
        return None
    exc = task.exception()
    if exc is not None:  # run_preview ловит всё сама; сюда — только ошибка в ней самой
        log.error("ошибка предпросмотра Aviasales (%s)", type(exc).__name__)
        return None
    return task.result()


def preview_metrics(preview: Preview | None) -> dict[str, float | None]:
    """Колонки предпросмотра для searches: не было строки — NULL."""
    if preview is None:
        return {"preview_seconds": None, "preview_min_price": None}
    return {"preview_seconds": preview.seconds, "preview_min_price": preview.min_price}
