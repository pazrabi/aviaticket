"""Общая карточка поездки, билет и уведомления для участников беседы."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from html import escape
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .clouds.content import (
    baggage,
    compact,
    dates,
    route,
    same_trip,
    times,
    total_label,
    way,
)
from .clouds.messages import btn
from .formatting import date_ru, format_details, money, site_label
from .models import Leg, Offer, Query
from .tg_text import split_html

if TYPE_CHECKING:
    from .group_store import GroupTrip


GROUP_MODES = {
    "drop": "Снижение от 3%",
    "changes": "Рост и снижение от 3%",
    "budget": "Только при входе в бюджет",
    "silent": "Без уведомлений",
}


def trip_title(q: Query) -> str:
    when = f"{dates(q)} {q.depart.year}"
    if q.return_date and q.depart.year != q.return_date.year:
        when = f"{date_ru(q.depart)} {q.depart.year} – {date_ru(q.return_date)} {q.return_date.year}"
    return f"<b>{escape(route(q))}</b> · {when}"


def _amount(price: int, q: Query) -> str:
    total = money(price, q.currency)
    if q.adults == 1:
        return total + " за одного"
    if price % q.adults:
        # Даже при входе в бюджет на 1 ₽ доля каждого остаётся видна.
        amount = f"{price / q.adults:,.2f}".replace(",", " ").replace(".", ",")
        average = amount + " ₽"
    else:
        average = money(price // q.adults, q.currency)
    return f"{total} {total_label(q)} · в среднем {average} на человека"


def _schedule(o: Offer, q: Query) -> list[str]:
    def leg_line(leg: Offer | Leg, day: date) -> str:
        flight = compact(", ".join(leg.flight_numbers or []) or leg.airline, 36)
        return escape(" · ".join(filter(None, (times(leg, day), way(leg), flight))))

    lines = [leg_line(o, q.depart)]
    if o.back and q.return_date:
        lines.append("Обратно " + leg_line(o.back, q.return_date))
    lines.append("🧳 " + escape(baggage(o)))
    return lines


def _observed(trip: GroupTrip) -> str:
    if trip.observed_at is None:
        return ""
    dt = datetime.fromtimestamp(trip.observed_at, ZoneInfo("Europe/Moscow"))
    return f"<i>Цена на {date_ru(dt.date())}, {dt:%H:%M} мск</i>"


def card(
    trip: GroupTrip,
    *,
    badge: str | None = None,
    show_upsell: bool = False,
) -> tuple[str, dict]:
    """Постоянное сообщение поездки. Отметки покупателей не меняют число мест в запросе."""
    sub = trip.sub
    q = sub.query()
    scope = "Выбранный рейс" if sub.flight_filter else "Весь маршрут"
    filters = sub.criteria.describe()
    if sub.baggage_mode != "any":
        filters.insert(0, "с багажом" if sub.baggage_mode == "with" else "без багажа")
    lines = ["✈️ " + trip_title(q), escape(" · ".join([scope, *filters]))]
    if badge:
        lines.append(escape(badge))
    lines.append("")
    if not trip.available and (trip.offer or sub.last_checked_at is not None):
        lines.append("<b>Сейчас нет подходящих билетов</b>")
    if trip.offer:
        label = "Последняя цена · " if not trip.available else ""
        lines.append(label + "<b>" + _amount(trip.offer.price, q) + "</b>")
        lines.extend(_schedule(trip.offer, q))
        lines.append(_observed(trip))
    else:
        lines.append(f"Проверяем цены {total_label(q)}.")

    mode = GROUP_MODES.get(sub.notification_mode, GROUP_MODES["drop"])
    if sub.threshold is not None:
        mode += " · бюджет до " + money(sub.threshold, q.currency)
    lines.extend(["", mode])
    count = len(trip.buyers)
    left = max(0, q.adults - count)
    progress = f"Билеты купили {count} из {q.adults}"
    lines.append(f"👥 {progress} · осталось {left}" if left else f"✅ {progress} · все в сборе")
    if count:
        lines.append(escape(", ".join(compact(name, 28) for name in trip.buyers.values())))

    rows = [
        [
            btn("Билет", f"grp:ticket:{sub.id}"),
            btn("История цен", f"grp:chart:{sub.id}"),
        ],
        [
            btn("Проверить цену", f"grp:refresh:{sub.id}"),
            btn("Я купил билет", f"grp:buy:{sub.id}"),
        ],
        [btn("Настройки", f"grp:settings:{sub.id}"), btn("Все поездки", "grp:list")],
    ]
    if show_upsell:
        rows.append([btn("✨ Plus · до 3 отслеживаний и пороги", "pay:plus:grp")])
    return "\n".join(lines), {"inline_keyboard": rows}


def _seller_url(url: str | None) -> bool:
    if not url or "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and parts.port != 0
        )
    except ValueError:
        return False


def ticket(trip: GroupTrip) -> tuple[str, dict]:
    """Показываем продавцов только для подтверждённого предложения."""
    sub, offer = trip.sub, trip.offer
    q = sub.query()
    rows = []
    if trip.available and offer:
        # Отдельные кнопки для ссылок. Сравнение цен и время берём из групповой подписки.
        details = replace(offer, fetched_at=None, prev_price=None, alts=None)
        text = format_details(details, q, show_link=False) + "\n" + _observed(trip)
        for item in (offer, *(offer.alts or [])[:5]):
            if not _seller_url(item.url) or item.currency != q.currency:
                continue
            action = "К билету" if item.url_is_direct else "Рейсы"
            label = f"{action} · {site_label(item.site)} · {money(item.price, q.currency)}"
            rows.append([{"text": label, "url": item.url}])
    else:
        text = trip_title(q) + "\nСейчас нет подходящих билетов. Проверьте цену ещё раз."
    if not rows:
        rows.append([btn("Проверить цену", f"grp:refresh:{sub.id}")])
    rows.append([btn("‹ К поездке", f"grp:show:{sub.id}")])
    return split_html(text)[0], {"inline_keyboard": rows}


def _reason(trip: GroupTrip, price: int, *, min_pct: int = 3) -> str | None:
    baseline = trip.baseline
    sub = trip.sub
    mode = sub.notification_mode
    if not baseline or mode == "silent":
        return None
    if sub.threshold is not None and price <= sub.threshold < baseline:
        return "🎯 Цена в пределах бюджета · до " + money(sub.threshold, "RUB")
    if mode in {"drop", "changes"} and (baseline - price) * 100 >= min_pct * baseline:
        return "📉 Цена снизилась"
    if mode == "changes" and (price - baseline) * 100 >= min_pct * baseline:
        return "📈 Цена выросла"
    return None


def next_baseline(trip: GroupTrip, offer: Offer, *, min_pct: int = 3) -> int:
    """Мелкие движения суммируются. Выход за бюджет разрешает новое уведомление о входе."""
    sub, before, now = trip.sub, trip.baseline, offer.price
    if not before or _reason(trip, now, min_pct=min_pct) or sub.notification_mode in {"silent", "budget"}:
        return now
    if sub.notification_mode == "drop" and now > before:
        return now
    if sub.threshold is not None and before <= sub.threshold < now:
        return now
    return before


def alert(trip: GroupTrip, offer: Offer, *, min_pct: int = 3) -> str | None:
    """Уведомление о цене отдельно от тихого обновления карточки."""
    reason = _reason(trip, offer.price, min_pct=min_pct)
    if not reason or not trip.baseline:
        return None
    q = trip.sub.query()
    delta = trip.baseline - offer.price
    lines = [
        f"<b>{reason}</b>",
        trip_title(q),
        f"Было {money(trip.baseline, q.currency)} → <b>{money(offer.price, q.currency)}</b>",
        ("Экономия " if delta > 0 else "Дороже на ") + _amount(abs(delta), q),
    ]
    if trip.offer and not trip.sub.flight_filter and not same_trip(trip.offer, offer):
        lines.append("<b>Изменился рейс</b>")
    lines.extend(_schedule(offer, q))
    return "\n".join(lines)
