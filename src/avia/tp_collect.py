"""Наблюдения из кэша для обучения. Живой поиск не ждёт записи в архив."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from . import tp_recent
from .models import Query
from .tp_research import ObservationArchive

log = logging.getLogger(__name__)

BACKGROUND_TIMEOUT = 10.0
_writes: set[asyncio.Task] = set()
# Один токен на процесс бота. Оба источника наблюдений расходуют одну квоту.
_resume_at = 0.0


def enabled(settings: Any) -> bool:
    return bool(
        getattr(settings, "forecast_tp", False) and getattr(settings, "forecast_enabled", False)
        and getattr(settings, "tp_token", "") and getattr(settings, "forecast_dir", None)
    )


def _retry_delay(value: str) -> float:
    try:
        if value.isascii() and value.isdecimal():
            return max(60.0, float(int(value)))
        return max(60.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 900.0


async def fetch_latest(settings: Any, q: Query, timeout: float) -> list[tp_recent.Observation] | None:
    """Вернуть None при паузе API. Ответы без подходящих цен дают пустой список."""
    global _resume_at
    if enabled(settings) and time.monotonic() < _resume_at:
        return None
    try:
        return await asyncio.wait_for(tp_recent.fetch(q, settings.tp_token), timeout=timeout)
    except httpx.HTTPStatusError as exc:
        if enabled(settings) and exc.response.status_code in (429, 503):
            delay = _retry_delay(exc.response.headers.get("Retry-After", "").strip())
            _resume_at = max(_resume_at, time.monotonic() + delay)
        raise


def _record(directory: Path, items: list[tp_recent.Observation]) -> None:
    ObservationArchive(directory).record(items)


async def _save(settings: Any, items: list[tp_recent.Observation]) -> int | None:
    try:
        if items:
            await asyncio.to_thread(_record, Path(settings.forecast_dir), items)
        return len(items)
    except (sqlite3.Error, OSError, ValueError, RuntimeError, OverflowError) as exc:
        log.warning("tp_collect archive_error=%s", type(exc).__name__)
        return None


def record_preview(settings: Any, items: list[tp_recent.Observation]) -> None:
    """Сохранить ответ до отбора подсказки. Окончание поиска не прерывает запись."""
    if enabled(settings) and items:
        task = asyncio.create_task(_save(settings, items))
        _writes.add(task)
        task.add_done_callback(_writes.discard)


async def collect_background(settings: Any, q: Query) -> int | None:
    """Одна попытка на штатный фоновый поиск. Результат — число строк API до дедупликации."""
    if not enabled(settings) or not tp_recent.supported(q) or q.depart <= date.today():
        return None
    try:
        items = await fetch_latest(settings, q, BACKGROUND_TIMEOUT)
    except httpx.HTTPStatusError as exc:
        log.warning("tp_collect http=%d", exc.response.status_code)
        return None
    except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
        log.warning("tp_collect fetch_error=%s", type(exc).__name__)
        return None
    if items is None:
        return None
    return await _save(settings, items)
