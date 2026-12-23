"""Общие значения для иллюстраций, кнопок и текстового режима. Время всегда местное."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from ..filters import _extract_time, parse_duration_minutes, total_duration_minutes
from ..formatting import date_ru, money
from ..models import Leg, Offer, Query
from ..offers import baggage_state, compute_offer_id, same_flight
from ..parsing import city_name
from .preferences import View, sky


def compact(value: str | None, limit: int = 100) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def city(code: str) -> str:
    return {"LED": "Петербург", "MRV": "Минводы"}.get(code) or city_name(code)


def route(q: Query, short: bool = False) -> str:
    origin = "СПб" if short and q.origin == "LED" else city(q.origin)
    return origin + (" ⇄ " if q.return_date else " → ") + city(q.destination)


def dates(q: Query) -> str:
    if not q.return_date:
        return date_ru(q.depart)
    if q.depart.strftime("%Y%m") == q.return_date.strftime("%Y%m"):
        return f"{q.depart.day}–{date_ru(q.return_date)}"
    return f"{date_ru(q.depart)} – {date_ru(q.return_date)}"


def total_label(q: Query) -> str:
    return {1: "за одного", 2: "за двоих"}.get(q.adults, f"за {q.adults} чел.")


def clock(leg: Offer | Leg, *, arrival: bool = False) -> str:
    result = (
        _extract_time(leg.arrive_time, leg.arrive_at) if arrival else _extract_time(leg.depart_time, leg.depart_at)
    )
    return "%02d:%02d" % result if result else ""


def flight_scene(leg: Leg | Offer) -> str:
    value = clock(leg)
    return sky(int(value[:2])) if value else "sunset"


def local_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except (TypeError, ValueError):
        return None


def arrival_date(leg: Leg | Offer, departure: date) -> date | None:
    # Не вычисляем по часам или длительности: самолёт мог сменить часовой пояс.
    actual = local_date(leg.arrive_at)
    return actual if actual and actual != departure else None


def shift(leg: Leg | Offer, departure: date) -> str:
    day = arrival_date(leg, departure)
    return f"{(day - departure).days:+d}" if day else ""


def times(leg: Offer | Leg, departure: date) -> str:
    arrive = clock(leg, arrival=True)
    return f"{clock(leg) or '—'} → {arrive or '—'}{shift(leg, departure)}"


def duration(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    return " ".join(part for part in (f"{hours} ч" if hours else "", f"{mins} мин" if mins else "") if part)


def travel_time(leg: Offer | Leg) -> str:
    minutes = parse_duration_minutes(leg.duration)
    return duration(minutes) if minutes else compact(leg.duration, 18) or "—"


def baggage(o: Offer, brief: bool = False) -> str:
    state = baggage_state(o)
    if brief and state is not None:
        return "с багажом" if state else "без багажа"
    return compact(o.baggage, 36) or "багаж не указан"


def with_airline(text: str, leg: Offer | Leg) -> str:
    name = compact(leg.airline)
    # Без названия некоторые сервисы возвращают внутренний числовой ID.
    return f"{text} · {name}" if any(c.isalpha() for c in name) else text


def transfer(leg: Offer | Leg) -> str:
    if leg.transfers is None:
        return "пересадки не указаны"
    if leg.transfers == 0:
        return "прямой"
    if leg.transfers == 1:
        return "1 пересадка"
    return f"{leg.transfers} " + ("пересадки" if leg.transfers < 5 else "пересадок")


def layover_name(raw: str) -> str:
    value = compact(raw)
    if re.match(r"^[A-Z]{3}(?:,|$)", value):
        code = value[:3]
        name = city_name(code)
        if name != code:
            value = name.split(",")[0] + value[3:]
    return re.sub(r",\s*(?=\d+\s*(ч|мин|м\b))", " · ", value)


def connection(leg: Offer | Leg) -> str:
    if leg.transfers != 1 or not leg.layovers:
        return transfer(leg)
    return layover_name(leg.layovers[0]) or transfer(leg)


def way(leg: Offer | Leg) -> str:
    label = connection(leg)
    if label == transfer(leg):
        return label
    place = label.split(" · ")[0].split(",")[0]
    if not place or place[0].isdigit():
        return transfer(leg)
    return "через Москву" if place == "Москва" else f"пересадка · {place}"


def capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def fare(o: Offer) -> str:
    return money(o.price, o.currency)


def same_trip(first: Offer, second: Offer) -> bool:
    if compute_offer_id(first) == compute_offer_id(second):
        return True
    if not same_flight(first, second):
        return False
    for a, b in ((first, second), (first.back, second.back)):
        if a and b and a.flight_numbers and b.flight_numbers and a.flight_numbers != b.flight_numbers:
            return False
    return True


@dataclass(frozen=True)
class Change:
    query: Query
    current: Offer
    before: int | None = None
    previous: Offer | None = None  # прежний снимок, не сегодняшняя цена прежнего рейса
    former: Offer | None = None  # прежний рейс, если он ещё есть в текущей выдаче
    reasons: tuple[str, ...] = ()
    threshold: int | None = None

    @property
    def changed(self) -> bool:
        return self.previous is not None and not same_trip(self.previous, self.current)

    @property
    def comparable(self) -> bool:
        return bool(self.before) and (self.before != self.current.price or self.changed or self.conditions_changed)

    @property
    def conditions_changed(self) -> bool:
        p, o = self.previous, self.current
        return bool(p and (p.baggage != o.baggage or p.carry_on != o.carry_on or p.site != o.site))

    def difference(self, mode: str = "rub") -> str:
        if not self.before or self.before == self.current.price or mode == "off":
            return ""
        value = self.current.price - self.before
        sign = "−" if value < 0 else "+"
        pct = round(abs(value) / self.before * 100)
        percent = f"{sign}{pct}%" if pct else f"{sign}<1%"
        price = sign + money(abs(value), self.current.currency)
        return {"pct": percent, "both": f"{price} ({percent})"}.get(mode, price)

    def summary(self) -> str:
        p, o = self.previous, self.current
        if not p:
            return "По сравнению с прошлой ценой"
        a, b = total_duration_minutes(p), total_duration_minutes(o)
        notes = []
        if a and b and a != b:
            notes.append(f"На {duration(abs(b - a))} " + ("дольше" if b > a else "быстрее"))
        arrive = arrival_date(o, self.query.depart)
        if arrive and arrive != arrival_date(p, self.query.depart):
            notes.append("прилёт " + date_ru(arrive))
        if notes:
            return capital(" · ".join(notes))
        if p.baggage != o.baggage:
            return "Теперь " + baggage(o)
        if self.changed:
            return "Другой вылет" + (" в " + clock(o) if clock(o) else "")
        if p.carry_on != o.carry_on:
            return "Изменилась ручная кладь"
        if p.site != o.site:
            return "Другой продавец"
        return "Тот же вылет"

    def lines(self, view: View) -> list[str]:
        """Короткая лента. Смену вылета, потерю багажа и перенос прилёта показываем всегда."""
        o, p, q = self.current, self.previous, self.query
        details = [dates(q)]
        if view.departure and clock(o):
            details.append(times(o, q.depart) if view.arrival and clock(o, arrival=True) else clock(o))
        elif view.arrival and clock(o, arrival=True):
            details.append("прилёт " + clock(o, arrival=True))
        if q.adults > 1:
            details.append(total_label(q))
        if not q.return_date and not self.changed and (view.departure or o.transfers != 0):
            details.append(transfer(o))
        lines = [" · ".join(details)]
        if o.back and q.return_date:
            title = "Туда и обратно"
            if view.departure and clock(o.back):
                title = "Обратно " + (times(o.back, q.return_date) if view.arrival else clock(o.back))
            if o.transfers == o.back.transfers == 0:
                title += " · оба прямые"
            else:
                title += " · " + transfer(o.back)
            lines.append(title)
            if o.transfers != 0 and not self.changed:
                lines.append("Туда · " + transfer(o))
            back_day = arrival_date(o.back, q.return_date)
            if back_day:
                lines.append("Обратно прилёт " + date_ru(back_day))
        if self.changed:
            lines.append("Теперь " + way(o) if o.transfers != 0 else "Другой вылет · " + (clock(o) or transfer(o)))
        show_bag = view.baggage or not o.baggage or bool(p and p.baggage != o.baggage)
        day = arrival_date(o, q.depart)
        if day:
            lines.append("Прилёт " + date_ru(day) + (" · " + baggage(o, True) if show_bag else ""))
        elif show_bag:
            lines.append(capital(baggage(o, True)))
        if view.airline and o.airline:
            lines.append(compact(o.airline, 40))
        if view.previous and self.before:
            lines.append(("Было от " if self.changed else "Было ") + money(self.before, o.currency))
        if self.threshold is not None and o.price <= self.threshold:
            lines.append("В бюджете до " + money(self.threshold, o.currency))
        elif self.reasons and not self.difference(view.delta):
            lines.append(capital(self.reasons[0].split(" на ")[0]))
        return lines


def event_for(q: Query, offer: Offer, previous: Offer | None, pool: list[Offer]) -> Change:
    if previous and previous.currency == offer.currency:
        former = next((o for o in pool if same_trip(previous, o)), None)
        return Change(q, offer, previous.price, previous, former)
    return Change(q, offer, offer.prev_price)


@dataclass(frozen=True)
class Connection:
    label: str
    arrival: str = ""
    next_departure: str = ""

    def formatted(self) -> str:
        if not self.arrival:
            return self.label
        return (
            f"{self.label}\n{date_ru(local_date(self.arrival))} · {self.arrival[11:16]} → "
            f"{date_ru(local_date(self.next_departure))} · {self.next_departure[11:16]}"
        )


def stops(o: Offer) -> list[Connection]:
    result = []
    for direction, leg in (("Туда", o), ("Обратно", o.back)):
        if not leg:
            continue
        for i, raw in enumerate(leg.layovers or []):
            label = (direction + " · " if o.back else "") + layover_name(raw)
            known = leg.layover_times or []
            pair = known[i] if i < len(known) else []
            if len(pair) == 2 and all(
                local_date(t) and re.fullmatch(r"[0-2]\d:[0-5]\d", t[11:16]) and t[11:13] < "24" for t in pair
            ):
                result.append(Connection(label, *pair))
            else:
                result.append(Connection(label))
    return result
