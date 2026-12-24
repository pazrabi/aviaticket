"""Прогноз для последней цены, которую видит человек в истории маршрута."""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime, timezone

from . import forecast
from .config import Settings
from .history import PriceHistory
from .models import Query
from .tp_recent import supported

log = logging.getLogger(__name__)


def forecast_line(
    history: PriceHistory,
    settings: Settings,
    q: Query,
    last: tuple[float, int],
    now: float,
) -> str | None:
    """Запускается в рабочем потоке. Если сравнение ненадёжно, остаётся совет по правилам."""
    observed_at, price = last
    if not supported(q) or q.depart <= datetime.fromtimestamp(now).date():
        return None
    if price <= 0 or not 0 <= now - observed_at < 86400:
        return None

    try:
        # У графика есть и восстановленные дневные точки. Проверяем число реальных
        # поисков и последнюю точку. route_stats объединяет все валюты маршрута.
        with closing(history._connect()) as db:
            samples, latest, rub_only = db.execute(
                """SELECT count(DISTINCT CASE WHEN observed_at >= ? THEN NULLIF(search_id, '') END),
                          max(observed_at), min(currency = 'RUB' AND site != 'aviasales_cache')
                   FROM price_history
                   WHERE origin=? AND destination=? AND depart=? AND return_date IS ?
                     AND adults=? AND observed_at <= ?""",
                (now - 30 * 86400, q.origin, q.destination, q.depart.isoformat(),
                 q.return_date.isoformat() if q.return_date else None, q.adults, now),
            ).fetchone()
        if samples < 10 or latest != observed_at or not rub_only:
            return None
        stats = history.route_stats(q, now=now)
        if not stats or stats.get("last_price") != price:
            return None
        prob = forecast.predict_drop_prob(
            history, q, stats=stats, forecast_dir=settings.forecast_dir, now=now,
            use_tp=getattr(settings, "forecast_tp", False),
        )
        if prob is None or not 0 <= prob <= 1:
            return None
        pct = round(100 * prob)
        chance = "менее 1%" if pct == 0 else "более 99%" if pct == 100 else f"{pct}%"
        when = datetime.fromtimestamp(observed_at, timezone.utc).strftime("%d.%m %H:%M UTC")
        return (
            "🔮 <b>Прогноз модели</b>\n"
            f"Шанс снижения цены на 5% или больше до вылета — <b>{chance}</b>.\n"
            f"Сравниваем с последним замером ({when})."
        )
    except Exception:
        log.exception("Прогноз для истории цен недоступен")
        return None
