"""Прогноз для последней цены, которую видит человек в истории маршрута."""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import forecast
from .config import Settings
from .history import PriceHistory
from .models import Query
from .tp_recent import supported

log = logging.getLogger(__name__)


def checked_probability(
    history: PriceHistory,
    settings: Settings,
    q: Query,
    last: tuple[float, int],
    now: float,
    *,
    shadow: bool = False,
) -> float | None:
    """Общие проверки для истории и теневого прогноза по свежему поиску."""
    observed_at, price = last
    today = datetime.fromtimestamp(now).date()
    if not settings.forecast_enabled or not supported(q) or (q.depart - today).days <= forecast.MIN_FUTURE_DAYS:
        return None
    if price <= 0 or not 0 <= now - observed_at < 86400 or datetime.fromtimestamp(observed_at).date() != today:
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
        if samples < forecast.MIN_RECENT_SEARCHES or latest != observed_at or not rub_only:
            return None
        stats = history.route_stats(q, now=now)
        if not stats or stats.get("last_price") != price:
            return None
        prob = forecast.predict_drop_prob(
            history, q, stats={**stats, "observed_at": observed_at}, forecast_dir=settings.forecast_dir, now=now,
            use_tp=getattr(settings, "forecast_tp", False), shadow=shadow,
        )
        return prob if prob is not None and 0 <= prob <= 1 else None
    except Exception as exc:  # noqa: BLE001 — прогноз не должен прерывать показ истории.
        log.warning("Прогноз цены недоступен (%s)", type(exc).__name__)
        return None


def forecast_line(
    history: PriceHistory,
    settings: Settings,
    q: Query,
    last: tuple[float, int],
    now: float,
) -> str | None:
    """Если сравнение ненадёжно, остаётся совет по правилам."""
    prob = checked_probability(history, settings, q, last, now)
    if prob is None:
        return None
    pct = round(100 * prob)
    chance = "менее 1%" if pct == 0 else "более 99%" if pct == 100 else f"{pct}%"
    when = datetime.fromtimestamp(last[0], timezone.utc).strftime("%d.%m %H:%M UTC")
    today = datetime.fromtimestamp(now).date()
    days = min(forecast.HORIZON_DAYS, (q.depart - today).days - 1)
    end = today + timedelta(days=days)
    period = f"за следующие {days} {'дня' if days < 5 else 'дней'} (по {end:%d.%m} включительно)"
    return (
        "🔮 <b>Прогноз модели</b>\n"
        f"С вероятностью <b>{chance}</b> сопоставимый тариф подешевеет на 5% или больше {period}.\n"
        f"Сравниваем с последним замером ({when})."
    )
