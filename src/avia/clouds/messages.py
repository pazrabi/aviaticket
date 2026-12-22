"""Экраны в Telegram. У любого изображения есть обычный текст и нативная клавиатура."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from html import escape

from ..formatting import date_ru, format_details, money, site_label
from ..models import Offer, Query
from ..offers import compute_offer_id
from ..store import SearchSnapshot
from ..tg_text import html_to_plain
from . import art
from .content import (
    Change,
    baggage,
    capital,
    clock,
    compact,
    dates,
    event_for,
    fare,
    route,
    stops,
    times,
    total_label,
    travel_time,
    way,
)
from .preferences import View
from .tracking import Notice, flight_filter

Button = dict[str, str | dict[str, str]]
Rows = list[list[Button]]
BLUE, GREEN = "primary", "success"


@dataclass(frozen=True)
class Page:
    text: str
    rows: Rows
    render: Callable[[], bytes] | None = None
    caption: str = ""
    cover_key: str = ""

    @property
    def markup(self) -> dict:
        return {"inline_keyboard": self.rows}


def btn(label: str, data: str, style: str = "") -> Button:
    if not 1 <= len(data.encode()) <= 64:
        raise ValueError("Недопустимый размер callback_data")
    result: Button = {"text": label, "callback_data": data}
    if style:
        result["style"] = style
    return result


def icon(view: View, symbol: str, label: str) -> str:
    return f"{symbol} {label}" if view.icons else label


def icon_ids(raw: str) -> dict[str, str]:
    symbols = {"search": "🔎", "bell": "🔔", "info": "ℹ️", "ticket": "🎫", "choice": "🔀"}
    result = {}
    for pair in raw.split(","):
        name, _, value = pair.strip().partition("=")
        if name in symbols and 1 <= len(value) <= 20 and value.isascii() and value.isdigit() and int(value):
            result[symbols[name]] = value
    return result


def custom_icons(markup: dict, icons: dict[str, str]) -> dict:
    """Замена только видимых значков. Исходная клавиатура остаётся для повторной отправки."""
    if not icons or "inline_keyboard" not in markup:
        return markup
    rows = []
    changed = False
    for row in markup["inline_keyboard"]:
        buttons = []
        for button in row:
            symbol, _, label = button["text"].partition(" ")
            if label and symbol in icons:
                button = {**button, "text": label, "icon_custom_emoji_id": icons[symbol]}
                changed = True
            buttons.append(button)
        rows.append(buttons)
    return {**markup, "inline_keyboard": rows} if changed else markup


def styled(markup: dict | None, view: View) -> dict | None:
    """Разметка существующих шагов диалога, включая старые кнопки после обновления."""
    if not markup:
        return None
    for row in markup.get("inline_keyboard", ()):
        for b in row:
            key = b.get("callback_data", "")
            action = key.partition(":")[0]
            if key == "menu:go" or action in {"search", "restore"} or b.get("url"):
                b["style"] = GREEN
            elif action == "unsub":
                b["style"] = "danger"
            elif key in ("menu:track", "menu:help") or action in {"ticket", "repeat", "sub", "trip", "sug"}:
                b["style"] = BLUE
            symbol = {"menu:go": "🔎", "menu:track": "🔔", "menu:help": "ℹ️"}.get(key)
            if symbol and b["text"][:1].isalpha():
                b["text"] = icon(view, symbol, b["text"])
    return markup


def price_caption(q: Query, offer: Offer) -> str:
    return f"<b>{escape(route(q, short=True))} · {escape(fare(offer))}</b>"


def is_timetable(offers: list[Offer], q: Query) -> bool:
    return bool(
        offers and any(clock(o) for o in offers) and all(bool(q.return_date) == bool(o.back) for o in offers)
    )


def fill_board(snap: SearchSnapshot) -> list[Offer]:
    """Дополняем рекомендации до четырёх вариантов с разным временем, если они есть."""
    shown = list(snap.flat[: snap.initial_count])
    used = {clock(o) for o in shown}
    if len(shown) < 4 and is_timetable(shown, snap.query):
        for o in sorted(snap.pool, key=lambda x: x.price):
            if (
                clock(o)
                and clock(o) not in used
                and o.currency == snap.query.currency
                and bool(o.back) == bool(snap.query.return_date)
            ):
                shown.append(o)
                used.add(clock(o))
                if len(shown) == 4:
                    break
    return shown


def board_page(
    snap: SearchSnapshot, view: View, *, page: int = 0, pending: int = 0, section: str = "board"
) -> Page:
    sid, q = snap.result_id, snap.query
    initial = snap.initial_count if snap.initial_count is not None else len(snap.flat)
    first = initial + (page - 1) * 5 if page else 0
    shown = snap.flat[first : first + 5] if page else snap.flat[:initial]
    more = len(snap.pool) > first + len(shown)
    route_line = f"<b>{escape(route(q))}</b>\n{dates(q)} · {total_label(q)}"
    notes = []
    filters = snap.criteria.describe()
    if snap.baggage_mode != "any":
        filters.insert(0, "с багажом" if snap.baggage_mode == "with" else "без багажа")
    if filters:
        notes.append(escape(" · ".join(filters)))
    checked = sum(r.ok for r in snap.results)
    total = len(snap.results) + pending
    if pending or checked != total:
        notes.append(f"Проверено {checked} из {total} сервисов" + (" · поиск продолжается" if pending else ""))
    if any(r.partial for r in snap.results):
        notes.append("Часть вариантов ещё не подтверждена.")
    ages = {r.site: r.cached_age for r in snap.results}
    age = max((getattr(o, "cached_age", None) or ages.get(o.site) or 0 for o in shown), default=0)
    if age:
        notes.append(f"Есть цены из кеша · до {math.ceil(age / 60)} мин назад")
    if snap.history_hint and not page:
        notes.append(escape(compact(html_to_plain(snap.history_hint), 120)))
    if view.caption and shown:
        best = min(shown, key=lambda o: o.price)
        notes.insert(0, f"<b>{escape(route(q, True))} · от {escape(fare(best))}</b>")
    caption = "\n".join(notes)
    lines = [route_line] + notes
    departures = [clock(o) for o in shown]
    labels = [d if d and departures.count(d) == 1 else times(o, q.depart) for d, o in zip(departures, shown)]
    choices = []
    for i, o in enumerate(shown):
        number = first + i + 1
        label = labels[i] if departures[i] and labels.count(labels[i]) == 1 else f"{number} · {fare(o)}"
        choices.append(btn(label, f"ticket:{sid}:{compute_offer_id(o)}", BLUE))
        detail = f"{number}. {fare(o)} · {times(o, q.depart)}\n{capital(way(o))} · {baggage(o)} · {travel_time(o)}"
        if o.back and q.return_date:
            detail += "\nОбратно " + times(o.back, q.return_date) + " · " + way(o.back)
        lines.append("\n" + escape(detail))
    rows = []
    main = btn("‹ К табло", f"list:{sid}:compact")
    if section == "extra":
        if more:
            rows.append([btn("Ещё билеты", f"more:{sid}:1", BLUE)])
        rows.extend(
            [
                [btn("История цен", f"hist:{sid}"), btn("Обновить", f"repeat:{sid}")],
                [btn("Показать текстом", f"board:{sid}:text"), btn("Все продавцы", f"deep:{sid}")],
                [main],
            ]
        )
    else:
        size = 4 if all(len(x["text"]) <= 5 for x in choices) and len(choices) <= 4 else 2
        if len(choices) == 5 and all(len(x["text"]) <= 5 for x in choices):
            size = 3
        rows.extend(choices[i : i + size] for i in range(0, len(choices), size))
        if page:
            nav = [main]
            if page > 1:
                nav.insert(0, btn("Назад", f"more:{sid}:{page - 1}"))
            if more:
                nav.append(btn("Дальше", f"more:{sid}:{page + 1}"))
            rows.extend([nav, [btn("Все продавцы", f"deep:{sid}")]])
        else:
            rows.extend(
                [
                    [btn(icon(view, "🔔", "Следить за ценой"), f"board:{sid}:watch")],
                    [
                        btn("Даты", f"dates:{sid}"),
                        btn("Условия" + (" ✓" if filters else ""), f"filters:{sid}"),
                        btn("Ещё", f"board:{sid}:extra"),
                    ],
                ]
            )
            if section == "text":
                rows.append([main])
    illustration = partial(art.board, q, shown, view.scene()) if view.images and section != "text" else None
    return Page("\n".join(lines), rows, illustration, caption)


def watch_menu(snap: SearchSnapshot, selected: Offer | None = None) -> Page:
    sid = snap.result_id
    q = snap.query
    title = f"<b>За чем следить?</b>\n{escape(route(q))} · {dates(q)}\n"
    offers = [selected] if selected else snap.flat[: snap.initial_count]
    rows = []
    for o in offers:
        if not flight_filter(o) or bool(o.back) != bool(q.return_date):
            continue
        label = f"{times(o, q.depart)} · {o.airline or site_label(o.site)}"
        if o.back:
            label = f"{times(o, q.depart)} · обратно {clock(o.back)}"
        if selected:
            title += f"\n<b>Вылет в {clock(o)}</b>\n{escape(o.airline or site_label(o.site))} · {escape(way(o))}\n"
            label = f"Только вылет в {clock(o)}"
        rows.append([btn(compact(label, 36), f"pin:{sid}:{compute_offer_id(o)}", BLUE if selected else "")])
    title += "\n<b>Весь маршрут</b>\nМинимальная цена с учётом ваших условий."
    whole = [btn("Весь маршрут", f"track:{sid}", "" if rows and selected else BLUE)]
    if not selected:
        rows.insert(0, whole)
    else:
        rows.append(whole)
    back = f"ticket:{sid}:{compute_offer_id(selected)}" if selected else f"list:{sid}:compact"
    rows.append([btn("‹ Назад", back)])
    return Page(title, rows)


def seller_buttons(o: Offer, view: View, all_sites: bool = False) -> Rows:
    rows = []
    for item in [o, *((o.alts or [])[:5] if all_sites else [])]:
        if item.url and item.url.startswith(("https://", "http://")):
            label = "К билету" if item.url_is_direct else "Рейсы"
            text = label + " · " + site_label(item.site)
            if all_sites:
                text += " · " + money(item.price, item.currency)
            rows.append(
                [
                    {
                        "text": text if all_sites else icon(view, "🎫", text),
                        "url": item.url,
                        "style": BLUE if rows else GREEN,
                    }
                ]
            )
    return rows


@dataclass(frozen=True)
class Journey:
    """Навигация из выдачи и из уведомления. Уведомления не заменяют последний поиск."""

    event: Change
    prefix: str
    via: str
    history: str
    watch: str
    old: str = ""
    is_notice: bool = False
    tip: str = ""

    @classmethod
    def search(cls, snap: SearchSnapshot, o: Offer) -> Journey:
        sid = snap.result_id
        pool = snap.pool or snap.flat
        best = min((f for f in pool if f.currency == snap.query.currency), key=lambda f: f.price, default=None)
        before = snap.previous_best if best and compute_offer_id(o) == compute_offer_id(best) else None
        event = event_for(snap.query, o, before, pool)
        prefix = f"air:{sid}:{compute_offer_id(o)}"
        old = f"ticket:{sid}:{compute_offer_id(event.former)}" if event.former else ""
        return cls(event, prefix, f"list:{sid}:compact", f"hist:{sid}", prefix + ":watch", old)

    @classmethod
    def notification(cls, sub_id: int, notice: Notice, former: bool = False) -> Journey:
        root = f"note:{sub_id}:{notice.key}"
        e = notice.event
        if former and e.former:
            return cls(
                Change(e.query, e.former),
                root + ":old",
                root + ":change",
                f"hist:sub:{sub_id}",
                f"sub:{sub_id}",
                is_notice=True,
            )
        return cls(
            e,
            root,
            root + ":alert",
            f"hist:sub:{sub_id}",
            f"sub:{sub_id}",
            root + ":old:ticket" if e.former else "",
            True,
            notice.tip,
        )

    def back(self) -> Button:
        text = (
            ("‹ К сравнению" if self.prefix.endswith(":old") else "‹ К уведомлению")
            if self.is_notice
            else "‹ К табло"
        )
        return btn(text, self.via)

    def ticket(self, view: View) -> Page:
        e, ref = self.event, self.prefix
        o, q = e.current, e.query
        rows = seller_buttons(o, view)
        if e.comparable:
            rows.append([btn(icon(view, "🔀", "Что изменилось?"), ref + ":change", BLUE)])
        layovers = o.layovers or (o.back and o.back.layovers)
        watch = btn("Подписка" if self.is_notice else "Следить", self.watch)
        if layovers:
            rows.append(
                [btn("Пересадка" if not o.back and o.transfers == 1 else "Пересадки", ref + ":via"), watch]
            )
        else:
            rows.append([btn(icon(view, "🔔", "Подписка" if self.is_notice else "Следить за ценой"), self.watch)])
        rows.append([self.back(), btn("Подробнее", ref + ":details")])
        hints = []
        if view.caption:
            hints.append(price_caption(q, o))
        if (age := getattr(o, "cached_age", None)) and age > 0:
            hints.append(f"Цена из кеша · {math.ceil(age / 60)} мин назад")
        if self.is_notice and o.fetched_at:
            minutes = int((time.time() - o.fetched_at) / 60)
            if minutes >= 5:
                hints.append("Проверьте цену ещё раз · данные старше " + str(minutes) + " мин")
        picture = partial(art.ticket, q, o) if view.images and is_timetable([o], q) else None
        return Page(format_details(o, q, show_link=False), rows, picture, "\n".join(hints))

    def details(self, view: View) -> Page:
        o, q = self.event.current, self.event.query
        rows = []
        if o.alts:
            rows.append([btn(f"Сравнить продавцов · {1 + min(len(o.alts), 5)}", self.prefix + ":sites", BLUE)])
        share = [
            route(q),
            date_ru(q.depart) + " · " + times(o, q.depart),
            " · ".join(filter(None, (o.airline, way(o), baggage(o)))),
        ]
        if o.back and q.return_date:
            share.append("Обратно " + date_ru(q.return_date) + " · " + times(o.back, q.return_date))
        share.append(f"{fare(o)} · {total_label(q)}")
        rows.extend(
            [
                [{"text": "Скопировать маршрут", "copy_text": {"text": "\n".join(share)[:240]}}],
                [btn("История цен", self.history), btn("Подписка" if self.is_notice else "Следить", self.watch)],
                [btn("‹ К билету", self.prefix + ":ticket")],
            ]
        )
        return Page(format_details(o, q) + ("\n\n" + self.tip if self.tip else ""), rows)

    def connection(self, view: View) -> Page:
        o, q = self.event.current, self.event.query
        lines = stops(o)
        rows = [[btn("‹ К билету", self.prefix + ":ticket", BLUE)], [self.back()]]
        text = "<b>Пересадки</b>\n" + escape(route(q) + " · " + dates(q)) + "\n"
        text += escape("\n".join(x.formatted() for x in lines) or "Время пересадки не указано")
        render = partial(art.layovers, q, o, lines) if view.images and 0 < len(lines) <= 8 else None
        return Page(text, rows, render)

    def sellers(self, view: View) -> Page:
        o, q = self.event.current, self.event.query
        rows = seller_buttons(o, view, True) + [[btn("‹ К билету", self.prefix + ":ticket")]]
        options = [(site_label(x.site), money(x.price, x.currency)) for x in [o, *(o.alts or [])[:5]]]
        text = escape(route(q) + "\n" + "\n".join(f"{site} · {v}" for site, v in options))
        return Page(text, rows, partial(art.sellers, q, o, options) if view.images else None)

    def compare(self, view: View) -> Page:
        e = self.event
        q, o = e.query, e.current
        if not e.comparable:
            return self.ticket(view)
        rows = [
            [
                btn(
                    icon(view, "🎫", "Билет · " + " · ".join(filter(None, [clock(o), fare(o)]))),
                    self.prefix + ":ticket",
                    BLUE,
                )
            ]
        ]
        if e.changed and self.old and e.former:
            rows.append([btn(f"Прежний · {clock(e.former)} · {fare(e.former)}", self.old)])
        if self.is_notice:
            rows.append([btn("Настройки подписки", self.watch)])
        else:
            rows.append([btn("За чем следить?", self.prefix + ":choose")])
        rows.append([self.back(), btn("История", self.history)])

        def line(item: Offer):
            body = f"{fare(item)} · {times(item, q.depart)}\n{way(item)} · {baggage(item)}"
            if item.back and q.return_date:
                body += "\nОбратно " + times(item.back, q.return_date)
            return escape(body)

        old = line(e.previous) if e.previous else escape(money(e.before, o.currency))
        text = (
            f"<b>{escape(e.difference()) or 'Та же цена'}</b>\n{escape(route(q))} · {dates(q)} · {total_label(q)}"
            f"\n\nБыло · {old}\n\nТеперь · {line(o)}\n\n{escape(e.summary())}"
        )
        return Page(
            text,
            rows,
            partial(art.comparison, e) if view.images else None,
            price_caption(q, o) if view.caption else "",
        )

    def alert(self, view: View) -> Page:
        e = self.event
        change = e.changed or e.conditions_changed
        action = self.prefix + (":change" if change else ":ticket")
        label = "Что изменилось?" if change else "К билету"
        rows = [[btn(icon(view, "🔀" if change else "🎫", label), action, BLUE)]]
        if view.history:
            rows.append([btn("История цен", self.history), btn("Подписка", self.watch)])
        tag = e.difference(view.delta)
        text = f"<b>{escape(route(e.query, True))}</b>\n<b>{escape(fare(e.current))}</b>"
        text += (" · " + escape(tag) if tag else "") + "\n" + escape("\n".join(e.lines(view)))
        return Page(
            text,
            rows,
            partial(art.alert, e, view) if view.cards else None,
            price_caption(e.query, e.current) if view.caption else "",
        )
