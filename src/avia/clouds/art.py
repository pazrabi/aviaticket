"""«За облаками». Иллюстрации для Bot API. Здесь нет учебных цен, городов и расписаний."""

from __future__ import annotations

from ..formatting import date_ru, money, site_label
from ..models import Leg, Offer, Query
from .canvas import BASE, CREAM, ICE, INK, MIST, PEACH, SUN, WHITE, Canvas, fits_line
from .content import (
    Change,
    Connection,
    arrival_date,
    baggage,
    capital,
    city,
    clock,
    compact,
    connection,
    dates,
    fare,
    flight_scene,
    local_date,
    route,
    shift,
    times,
    total_label,
    transfer,
    travel_time,
    way,
    with_airline,
)
from .preferences import View, sky


def _heading(c: Canvas, title: str, line: str) -> None:
    c.text(34, 74, title, 49, WHITE, 690, 594)
    c.text(36, 122, line, 35, SUN, 525, 566)


def _board_lines(o: Offer, width: int) -> tuple[str, ...]:
    path = capital(way(o))
    conditions = with_airline(baggage(o, True), o)
    line = f"{path} · {conditions}"
    # Переносим багаж вместе с перевозчиком, чтобы не обрезать название.
    if not fits_line(line, width, 490):
        return path, capital(conditions)
    return (line,)


def board(q: Query, offers: list[Offer], mode: str) -> bytes:
    """Сохраняем порядок предложений на кнопках и в нумерованном текстовом списке."""
    if not 1 <= len(offers) <= 5:
        raise ValueError("На табло помещается от одного до пяти рейсов")
    step = 194 if q.return_date else 147
    y = 246
    width, margin, duration_width = 960, 37, 192
    right = width - margin
    detail_width = right - margin - duration_width - 24
    line_height = 43
    details = [_board_lines(o, detail_width) for o in offers]
    bottom = y + step * len(offers) + line_height * sum(len(lines) - 1 for lines in details)
    c = Canvas(bottom + 69, mode, width=width)
    count = f"{q.adults} " + ("пассажир" if q.adults == 1 else "пассажира" if q.adults < 5 else "пассажиров")
    _heading(c, route(q), dates(q) + " · " + count)
    c.label(margin, 219, "Вылет")
    c.label(346, 219, "Прилёт")
    c.label(right, 219, total_label(q) if q.adults > 1 else "Цена", width=302, align="r")
    best = min((o.price for o in offers if o.currency == q.currency), default=None)
    arrivals = set()
    for i, (o, lines) in enumerate(zip(offers, details)):
        hot = o.currency == q.currency and o.price == best
        if i:
            c.line(margin - 1, y - 14, right + 1, y - 14)
        c.clock(margin, y, clock(o), hot)
        c.clock(346, y, clock(o, arrival=True), hot)
        c.arrow(267, y + 38, 54)
        day = arrival_date(o, q.depart)
        if day:
            arrivals.add(day)
            c.text(562, y + 31, shift(o, q.depart), 33, PEACH, 750, 58)
        c.text(right, y + 60, fare(o), 65, CREAM if hot else WHITE, 720, 302, "r")
        c.text(margin, y + 116, lines[0], 33, MIST, 490, detail_width)
        c.text(right, y + 116, travel_time(o), 32, ICE, 510, duration_width, "r")
        if len(lines) > 1:
            y += line_height
            c.text(margin, y + 116, lines[1], 33, MIST, 490, right - margin)
        if q.return_date:
            back = (
                "Обратно " + times(o.back, q.return_date) + " · " + with_airline(transfer(o.back), o.back)
                if o.back
                else "Расписание обратно не указано"
            )
            c.text(margin, y + 159, back, 33, MIST, 515, right - margin)
        y += step
    c.line(margin - 1, bottom - 10, right + 1, bottom - 10)
    detail = "Время местное"
    if len(arrivals) == 1:
        day = next(iter(arrivals))
        detail = f"{(day - q.depart).days:+d} · прилёт {date_ru(day)}"
    elif q.return_date:
        detail = "Цена за оба перелёта"
    c.text(margin, bottom + 37, detail, 32, ICE, 530, 654)
    return c.jpeg()


def _leg(c: Canvas, y: int, q: Query, leg: Leg | Offer, *, back: bool = False):
    start, end = (q.destination, q.origin) if back else (q.origin, q.destination)
    dep = (q.return_date if back else q.depart) or q.depart
    arrives = local_date(leg.arrive_at) if leg.transfers == 1 else arrival_date(leg, dep)
    c.text(37, y + 39, city(start), 36, MIST, 560, 311)
    c.text(863, y + 39, city(end), 36, MIST, 560, 311, "r")
    c.text(34, y + 132, clock(leg) or "—", 86, WHITE, 690, 284)
    c.text(863, y + 132, clock(leg, arrival=True) or "—", 86, WHITE, 690, 284, "r")
    c.label(450, y + 56, "В пути", 25, ICE, 195, "m")
    c.text(450, y + 111, travel_time(leg), 40, WHITE, 550, 274, "m")
    c.rail(y + 185, leg.transfers)
    if leg.transfers == 1 or arrives:
        c.text(37, y + 262, date_ru(dep), 34, ICE, 530, 230)
        if arrives:
            c.text(862, y + 262, date_ru(arrives), 34, PEACH if arrives != dep else ICE, 530, 230, "r")
    if leg.transfers == 1:
        c.text(450, y + 313, capital(connection(leg)), 42, CREAM, 610, 756, "m")
    else:
        status = "Без пересадок" if leg.transfers == 0 else capital(transfer(leg))
        c.text(450, y + 266, status, 36, CREAM, 575, 441 if arrives else 674, "m")


def ticket(q: Query, o: Offer) -> bytes:
    def height(leg):
        return 346 if leg.transfers == 1 else 302

    y = 377 + height(o)
    h = y + (48 + height(o.back) if o.back else 0) + 171
    c = Canvas(h, flight_scene(o), "ticket")
    day = arrival_date(o, q.depart)
    head = date_ru(q.depart)
    if day:
        head += " / ПРИЛЁТ " + date_ru(day)
    elif q.return_date:
        head += " / ОБРАТНО " + date_ru(q.return_date)
    c.label(36, 55, head, 28, WHITE, 520)
    c.text(31, 143, f"{q.origin} → {q.destination}", 82, WHITE, 670, 523)
    c.text(32, 327, fare(o), 83, SUN, 720, 390)
    air = compact(o.airline) or site_label(o.site)
    if o.back and o.back.airline and o.back.airline != o.airline:
        air = " / ".join(filter(None, (o.airline, o.back.airline)))
    c.text(864, 291, air, 41, WHITE, 625, 402, "r")
    c.text(
        864, 336, capital(total_label(q)) + (" · туда и обратно" if q.return_date else ""), 32, MIST, 490, 405, "r"
    )
    c.line(37, 361, 863, 361)
    _leg(c, 377, q, o)
    if o.back:
        c.line(34, y + 19, 250, y + 19)
        c.line(650, y + 19, 866, y + 19)
        c.label(450, y + 29, "Обратно · " + date_ru(q.return_date), 28, MIST, 366, "m")
        _leg(c, y + 48, q, o.back, back=True)
        y += height(o.back) + 48
    for x in range(0, 900, 20):
        c.line(x, y + 6, x + 10, y + 6, "#6175b7")
    for x in (0, 900):
        c.circle(x, y + 6, 14, "#071030")
    c.rect(47, y + 48, 18, 19, PEACH, 4)
    c.rect(51, y + 52, 10, 12, INK)
    c.rect(36, y + 56, 40, 31, PEACH, 5)
    c.rect(40, y + 60, 32, 23, BASE, 3)
    for x in (48, 64):
        c.line(x, y + 64, x, y + 80, PEACH, 3)
    c.text(96, y + 84, capital(baggage(o)), 36, WHITE, 575, 310)
    c.line(422, y + 34, 422, y + 110)
    carry = compact(o.carry_on, 46)
    if carry.casefold().startswith("ручная кладь"):
        carry = carry[len("ручная кладь") :].strip(" :–—")
    if carry.casefold() == "ручной клади нет":
        carry = "Нет"
    c.text(463, y + 52, "Ручная кладь", 31, MIST, 480, 383)
    c.text(463, y + 94, carry or "Не указана", 36, WHITE, 600, 393)
    return c.jpeg()


def comparison(event: Change) -> bytes:
    q, old, current = event.query, event.previous, event.current
    if not event.before:
        raise ValueError("Нет прежней цены")
    detailed = bool(old and (event.changed or event.conditions_changed))
    step = 228 + (47 if q.return_date else 0)
    h = 298 + step * 2 if detailed else 477
    c = Canvas(h, flight_scene(current))
    c.text(32, 93, event.difference().replace("−", "− ") or "Та же цена", 86, WHITE, 720, 567)
    c.text(37, 139, route(q) + " · " + dates(q), 35, SUN, 575, 570)
    if detailed and old:
        for i, o in enumerate((old, current)):
            y = 193 + i * step
            if i:
                c.line(36, y - 14, 864, y - 14)
            color = WHITE if i else MIST
            hi = CREAM if i else MIST
            c.label(38, y + 41, "Теперь" if i else "Было", 29, hi, 182)
            c.text(862, y + 45, fare(o), 52, hi, 720, 340, "r")
            c.text(34, y + 116, clock(o) or "—", 61, color, 655, 194)
            offset = shift(o, q.depart)
            c.text(819 if offset else 865, y + 116, clock(o, arrival=True) or "—", 61, color, 655, 181, "r")
            if offset:
                c.text(866, y + 90, offset, 31, CREAM, 710, 44, "r")
            c.rail(y + 95, o.transfers, small=True, color=color)
            condition = capital(way(o)) + " · " + baggage(o)
            if not event.changed and old.site != current.site:
                condition = site_label(o.site) + " · " + baggage(o)
            if old.carry_on != current.carry_on and not event.changed and old.baggage == current.baggage:
                condition = "Ручная кладь · " + (o.carry_on or "не указана")
            c.text(37, y + 184, condition, 37, color, 585 if i else 490, 817)
            if q.return_date:
                back = times(o.back, q.return_date) if o.back else "нет данных"
                c.text(37, y + 226, "Обратно " + back + " · " + total_label(q), 33, color, 520, 815)
        note = event.summary()
    else:
        c.label(37, 241, "Было")
        c.label(861, 241, "Теперь", 28, CREAM, 315, "r")
        c.text(34, 322, money(event.before, current.currency), 68, MIST, 720, 350)
        c.arrow(419, 293, 62)
        c.text(864, 322, fare(current), 68, CREAM, 720, 350, "r")
        note = " · ".join(
            filter(
                None,
                (clock(current), way(current), baggage(current, True), total_label(q) if q.adults > 1 else ""),
            )
        )
    c.rect(0, h - 103, 900, 103, "#243b89")
    c.arrow(36, h - 51, 35, CREAM)
    c.text(93, h - 40, note, 36, WHITE, 590, 611)
    return c.jpeg()


def alert(event: Change, view: View) -> bytes:
    lines = event.lines(view)
    delta = event.difference(view.delta)
    if len(delta) > 12:
        # Большие суммы и проценты вместе могут занять весь правый край с самолётом.
        lines.insert(0, delta)
        delta = ""
    c = Canvas(204 + len(lines) * 47, flight_scene(event.current), "alert")
    c.text(32, 61, route(event.query, short=True), 43, WHITE, 650, 596)
    price_width = 324 if len(delta) > 10 else 376
    used = c.text(30, 148, fare(event.current), 71, CREAM, 720, price_width)
    if delta:
        x = 56 + used
        c.text(x, 139, delta, 42, PEACH, 625, 628 - x)
    for i, label in enumerate(lines):
        important = label.startswith(("Теперь ", "Другой вылет", "−", "+"))
        c.text(
            35,
            212 + 47 * i,
            label,
            36,
            CREAM if important else MIST,
            645 if important else 510,
            665 if i == len(lines) - 1 else 825,
        )
    return c.jpeg()


def layovers(q: Query, o: Offer, lines: list[Connection]) -> bytes:
    if len(lines) == 1 and lines[0].arrival:
        stop = lines[0]
        a, b = stop.arrival, stop.next_departure
        c = Canvas(490, sky(int(b[11:13])))
        _heading(c, "Пересадка", stop.label)
        c.label(37, 245, "Прилёт · " + date_ru(local_date(a)), 31, width=395)
        c.label(863, 245, "Вылет · " + date_ru(local_date(b)), 31, width=395, align="r")
        c.clock(37, 279, a[11:16], True)
        c.clock(658, 279, b[11:16], True)
        for x in range(276, 618, 20):
            c.line(x, 317, x + 8, 317, ICE, 4)
        c.circle(450, 317, 43, INK)
        c.circle(450, 317, 31, CREAM)
        c.circle(450, 317, 27, INK)
        c.line(450, 299, 450, 317, CREAM, 4)
        c.line(450, 317, 463, 327, CREAM, 4)
        c.text(37, 443, "Местное время · " + route(q, True), 34, ICE, 520, 643)
    else:
        height = sum(135 if x.arrival else 97 for x in lines)
        c = Canvas(268 + height, flight_scene(o))
        _heading(c, "Пересадка" if len(lines) == 1 else "Пересадки", route(q) + " · " + dates(q))
        y = 193
        for i, line in enumerate(lines):
            if i:
                c.line(36, y, 864, y)
            c.text(37, y + 59, line.label, 42, WHITE, 615, 822)
            if line.arrival:
                c.text(37, y + 105, line.formatted().split("\n")[-1], 35, MIST)
            y += 135 if line.arrival else 97
        c.text(37, y + 26, "Уточните стыковку перед оплатой", 33, ICE, 510, 667)
    return c.jpeg()


def sellers(q: Query, o: Offer, options: list[tuple[str, str]]) -> bytes:
    height = 276 + len(options) * 105
    c = Canvas(height, flight_scene(o))
    _heading(c, "Один вылет" + (" в " + clock(o) if clock(o) else ""), route(q) + " · " + dates(q))
    for i, (name, value) in enumerate(options):
        y = 189 + i * 105
        if i:
            c.line(37, y, 863, y)
        c.text(35, y + 66, name, 43, WHITE, 585, 505)
        c.text(862, y + 69, value, 54, CREAM if not i else WHITE, 700, 289, "r")
    c.text(36, height - 41, "Цены " + total_label(q) + " · сверьте багаж", 33, ICE, 500, 649)
    return c.jpeg()
