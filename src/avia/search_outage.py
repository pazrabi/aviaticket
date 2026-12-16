"""Общий признак полного отказа поиска и безопасная диагностика."""
from __future__ import annotations

import json
import logging
from collections.abc import Sequence

from .models import Query, SiteResult

log = logging.getLogger("avia.bot")
OUTAGE_MESSAGE = (
    "К сожалению, поиск сейчас недоступен по техническим причинам. "
    "Приносим извинения за неудобства. Попробуйте позже."
)


def _unsupported(result: SiteResult) -> bool:
    error = result.error or ""
    return error in {
        "для этого сайта обратные билеты пока не поддерживаются",
        "сайт не ищет по отдельному аэропорту",
    }


def search_unavailable(results: Sequence[SiteResult], pending: Sequence[str] = ()) -> bool:
    if pending or any(r.ok for r in results):
        return False
    return not results or any(not _unsupported(r) for r in results)


def _error_category(result: SiteResult) -> str:
    error = (result.error or "").lower()
    if _unsupported(result):
        return "unsupported"
    if result.captcha or "капч" in error or "блокировк" in error:
        return "captcha_or_block"
    if "таймаут" in error or "timeout" in error:
        return "timeout"
    if any(s in error for s in ("телефон", "droidhub", "устройств")):
        return "device_or_hub"
    if any(s in error for s in ("сеть", "соединени", "connection")):
        return "network"
    if "недоступен" in error:
        return "unavailable"
    return "other"


def log_search_unavailable(query: Query, results: Sequence[SiteResult], search_id: str, mode: str) -> None:
    # Произвольные сообщения исключений и URL не записываем: они могут содержать секреты.
    event = {
        "search_id": search_id,
        "mode": mode,
        "origin": query.origin,
        "destination": query.destination,
        "depart": query.depart.isoformat(),
        "return_date": query.return_date.isoformat() if query.return_date else None,
        "sites": [{"site": r.site, "error_type": _error_category(r)} for r in results],
    }
    log.warning("search_unavailable %s", json.dumps(event, ensure_ascii=False))
