"""Прогноз для последней цены, которую видит человек в истории маршрута."""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import forecast
from .config import Settings
from .formatting import money
from .history import CACHED_PRICE_SITES, PriceHistory
from .models import Query

log = logging.getLogger(__name__)


def checked_forecasts(
    history: PriceHistory,
    settings: Settings,
    q: Query,
    last: tuple[float, int],
    now: float,
    *,
    shadow: bool = False,
) -> list[forecast.PriceForecast]:
    """Общие проверки для истории и теневого прогноза по свежему поиску."""
    observed_at, price = last
    today = datetime.fromtimestamp(now).date()
    if not settings.forecast_enabled or not forecast.supported(q) or (q.depart - today).days <= forecast.MIN_FUTURE_DAYS:
        return []
    if price <= 0 or not 0 <= now - observed_at < 86400 or datetime.fromtimestamp(observed_at).date() != today:
        return []

    try:
        # У графика есть и восстановленные дневные точки. Проверяем число реальных
        # поисков и последнюю точку. route_stats объединяет все валюты маршрута.
        with closing(history._connect()) as db:
            samples, latest, rub_only = db.execute(
                """SELECT count(DISTINCT CASE WHEN observed_at >= ? AND forecast_eligible IS NOT 0
                                           THEN NULLIF(search_id, '') END),
                          max(observed_at), min(currency = 'RUB' AND site NOT IN (?, ?))
                   FROM price_history
                   WHERE origin=? AND destination=? AND depart=? AND return_date IS ?
                     AND adults=? AND observed_at <= ?""",
                (now - 30 * 86400, *CACHED_PRICE_SITES, q.origin, q.destination, q.depart.isoformat(),
                 q.return_date.isoformat() if q.return_date else None, q.adults, now),
            ).fetchone()
        if samples < forecast.MIN_RECENT_SEARCHES or latest != observed_at or not rub_only:
            return []
        stats = history.route_stats(q, now=now)
        if not stats or stats.get("last_price") != price:
            return []
        points = forecast.predict_prices(
            history, q, stats={**stats, "observed_at": observed_at}, forecast_dir=settings.forecast_dir, now=now,
            use_tp=getattr(settings, "forecast_tp", False), shadow=shadow,
        )
        return [point for point in points if (point.drop_prob is not None and 0 <= point.drop_prob <= 1)
                or (point.drop_prob is None and point.outcomes)]
    except Exception as exc:  # noqa: BLE001 — прогноз не должен прерывать показ истории.
        log.warning("Прогноз цены недоступен (%s)", type(exc).__name__)
        return []


def _chance(prob: float) -> str:
    pct = round(100 * prob)
    return "менее 1%" if pct == 0 else "более 99%" if pct == 100 else f"{pct}%"


def _period(days: int, today, depart) -> str:
    end = today + timedelta(days=days)
    if days > forecast.HORIZON_DAYS and end == depart - timedelta(days=1):
        return f"до вылета (по {end:%d.%m} включительно)"
    unit = "дня" if 2 <= days <= 4 else "дней"
    return f"за следующие {days} {unit} (по {end:%d.%m} включительно)"


def _details(values: dict) -> list[str]:
    lines = []
    if "min_mean_rub" in values:
        lines.append(f"Ожидаемый минимум ≈ {money(values['min_mean_rub'], 'RUB')}")
    if "min_p50_rub" in values:
        lines.append(f"Типичный минимум ≈ {money(values['min_p50_rub'], 'RUB')}")
    if "min_p25_rub" in values:
        lines.append(f"Нижняя оценка минимума (25-й процентиль) ≈ {money(values['min_p25_rub'], 'RUB')}")
    if "rise_prob" in values:
        lines.append(f"Риск роста на 5% или больше к концу срока — {_chance(values['rise_prob'])}")
    if "rise_pct" in values:
        lines.append(f"Ожидаемая переплата при ожидании до конца срока — {values['rise_pct']:.1f}%")
    return lines


def action_verdict(
    drop_prob: float,
    *,
    buy_cutoff: float = 0.35,
    wait_cutoff: float = 0.65,
) -> tuple[str, str]:
    """Переводит вероятность скидки в понятный 3-статусный вердикт для пользователя."""
    if drop_prob <= buy_cutoff:
        return "buy", "🟢 Берите сейчас"
    if drop_prob >= wait_cutoff:
        return "wait", "🔵 Подождите · Включить отслеживание"
    return "hold", "🟡 Цена обычная · Мониторьте"


def forecast_line(
    history: PriceHistory,
    settings: Settings,
    q: Query,
    last: tuple[float, int],
    now: float,
    *,
    fallback: str = "",
) -> str | None:
    """Если сравнение ненадёжно, остаётся совет по правилам."""
    points = checked_forecasts(history, settings, q, last, now)
    if not points:
        return None
    when = datetime.fromtimestamp(last[0], timezone.utc).strftime("%d.%m %H:%M UTC")
    today = datetime.fromtimestamp(now).date()
    lines = ["🔮 <b>Прогноз модели</b>"]
    if q.adults > 1:
        lines.append(f"Общая стоимость за {q.adults} пасс.")
    for point in points:
        period = _period(point.days, today, q.depart)
        if point.drop_prob is not None:
            verdict_code, label = action_verdict(point.drop_prob)
            lines.append(f"<b>{label}</b>")
            lines.append(f"Шанс снижения на 5% или больше {period} — <b>{_chance(point.drop_prob)}</b>")
            if getattr(settings, "forecast_dir", None):
                try:
                    from .shadow_outcomes import ShadowOutcomeLogger

                    ShadowOutcomeLogger(settings.forecast_dir / "shadow_outcomes.sqlite").record(
                        origin=q.origin,
                        destination=q.destination,
                        depart=q.depart.isoformat(),
                        return_date=q.return_date.isoformat() if q.return_date else "",
                        adults=q.adults,
                        horizon_days=point.days,
                        model_version=forecast.MODEL_VERSION,
                        verdict=verdict_code,
                        score=float(point.drop_prob),
                        price_rub=int(last[1]),
                        ts=now,
                    )
                except Exception:  # noqa: BLE001 — журнал не должен прерывать показ прогноза.
                    log.debug("Не удалось записать исход в shadow_outcomes", exc_info=True)
        else:
            lines.append(f"<b>{period.capitalize()}</b>")
        lines.extend(_details(point.outcomes))
    lines.append(f"Сравниваем с последним замером ({when}).")
    if any("rise_pct" in p.outcomes for p in points):
        lines.append("При снижении цены переплату считаем равной нулю.")
    if fallback and not any(p.drop_prob is not None for p in points):
        lines.extend(["", fallback])
    return "\n".join(lines)
