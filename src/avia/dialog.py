from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum
from html import escape
import logging
import re
import secrets
import sqlite3
import time

from .criteria import (
    ALLOWED_DAY_PARTS,
    ALLOWED_MAX_TRANSFERS,
    DAY_PARTS,
    SearchCriteria,
)
from .clouds.content import Change, clock, dates, route
from .clouds.tracking import Notice, flight_filter
from .formatting import (
    build_compact_report,
    build_more_report,
    build_report,
    date_ru,
    format_details,
    money,
    site_label,
)
from .models import Offer, Query
from .offers import compute_offer_id
from .places import place_country
from .parsing import (
    ParseError,
    UnknownCityError,
    city_name,
    parse_date,
    parse_passengers,
    parse_query,
    parse_route,
    parse_return_date,
    suggest_cities,
    to_iata,
)
from .store import ResultStore, SearchSnapshot
from .subscriptions import NOTIFICATION_MODES, RecentSearch, Subscription, SubscriptionStore

log = logging.getLogger("avia.dialog")
MAX_SUBSCRIPTIONS = 3
RECENT_PAGE_SIZE = 5
HISTORY_BUTTON = ("История поиска", "menu:history")
BAGGAGE_LABELS = {"with": "с багажом", "without": "без багажа"}

# сайты, умеющие «туда и обратно» (все пять сайтов); пустое множество включает заглушку «скоро»
ROUND_TRIP_SITES: frozenset[str] = frozenset({"aviasales", "kupibilet", "yandex_travel", "tutu", "ozon_travel"})

HOME_CAPTION = (
    "<b>Куда летим?</b>\nСравню цены и сообщу о снижении.\n\n"
    "Можно одной строкой\n<i>Петербург Минводы 21.01</i>"
)
MENU_TEXT = "<b>Aviaticket</b>\n" + HOME_CAPTION

HELP = (
    "<b>Как найти билет</b>\n"
    "Напишите города и дату или нажмите «Найти билеты».\n"
    "<code>/price Москва Алматы 10.12</code>\n"
    "<code>/price MOW TAS 10.12 2</code> — на двоих.\n\n"
    "Нажмите время под табло, чтобы открыть билет. Время местное, +1 означает прилёт на следующий день. "
    "В «Ещё» есть текстовый список.\n\n"
    "В билете можно следить за конкретным вылетом или всем маршрутом.\n"
    "/history — повторить поиск или изменить условия\n"
    "/tracking — отслеживания цен\n"
    "/settings — настройки интерфейса (/view, /sky)"
)


class Step(str, Enum):
    MENU = "MENU"
    ORIGIN = "ORIGIN"
    DEST = "DEST"
    DATE = "DATE"
    TRIP = "TRIP"
    RETURN_DATE = "RETURN_DATE"
    BAGGAGE = "BAGGAGE"
    SEARCHING = "SEARCHING"
    DONE = "DONE"
    THRESHOLD = "THRESHOLD"


@dataclass
class Reply:
    text: str = ""
    keyboard: list[list[tuple[str, str]]] | None = None
    edit: bool = False
    answer: str | None = None
    surface: str = ""
    result_id: str = ""
    offer: Offer | None = None
    page: int = 0


@dataclass
class SearchRequest:
    query: Query
    baggage_mode: str = "any"
    criteria: SearchCriteria = field(default_factory=SearchCriteria)
    refresh: bool = False


@dataclass
class DeepSearchRequest:
    query: Query
    baggage_mode: str = "any"
    criteria: SearchCriteria = field(default_factory=SearchCriteria)
    snapshot: SearchSnapshot | None = None


@dataclass
class HistoryRequest:
    query: Query
    subscription_id: int | None = None


@dataclass
class Session:
    step: Step = Step.MENU
    origin: str | None = None
    destination: str | None = None
    depart: date | None = None
    return_date: date | None = None
    adults: int = 1
    baggage_mode: str = "any"
    dialog_id: str = field(default_factory=lambda: secrets.token_hex(6))
    criteria: SearchCriteria = field(default_factory=SearchCriteria)
    threshold_sub_id: int | None = None
    threshold_mode: str | None = None
    return_result_id: str | None = None
    currency: str = "RUB"
    history_page: int | None = None
    clear_through_id: int | None = None


def to_reply_markup(keyboard: list[list[tuple[str, str]]] | None) -> dict | None:
    if not keyboard:
        return None
    return {
        "inline_keyboard": [
            [{"text": text, "url" if target.startswith(("https://", "http://")) else "callback_data": target}
             for text, target in row]
            for row in keyboard
        ]
    }


def _edit_filters_button(result_id: str) -> tuple[str, str]:
    return "Изменить фильтры", f"filters:{result_id}:edit"


def compact_keyboard(
    dialog_id: str, *, has_more: bool, offers: list[Offer] | None = None,
    empty: bool = False, dropped_baggage: int = 0, dropped_criteria: int = 0,
    direct_only: bool = False,
) -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = []
    if empty:
        if dropped_criteria or dropped_baggage:
            rows.append([_edit_filters_button(dialog_id)])
        if dropped_criteria:
            label = "Показать с пересадками" if direct_only else "Ослабить фильтры"
            rows.append([(label, f"relax:{dialog_id}")])
        if dropped_baggage:
            rows.append([("Показать любой багаж", f"relax:{dialog_id}:bag")])
        rows.append([("Повторить поиск", f"repeat:{dialog_id}"), ("Изменить даты", f"dates:{dialog_id}")])
    else:
        if offers:
            choices = []
            for i, offer in enumerate(offers[:3], 1):
                ref = compute_offer_id(offer)
                choices.append((f"{i} · {money(offer.price, offer.currency)}", f"ticket:{dialog_id}:{ref}"))
            rows.extend([choices[:2]] + ([choices[2:]] if len(choices) > 2 else []))
        rows.append([("Следить за ценой маршрута", f"track:{dialog_id}")])
        if has_more:
            rows.append([("Ещё билеты", f"more:{dialog_id}:1")])
        rows.append([("Фильтры", f"filters:{dialog_id}"), ("Обновить цены", f"repeat:{dialog_id}")])
        rows.append([("История цен", f"hist:{dialog_id}"), ("Изменить даты", f"dates:{dialog_id}")])
    return rows


def _baggage_text(session: Session) -> str:
    arrow = "⇄" if session.return_date else "→"
    route = f"{escape(city_name(session.origin or ''))} {arrow} {escape(city_name(session.destination or ''))}"
    dates = f"{date_ru(session.depart)} {session.depart.year}" if session.depart else ""
    if session.return_date:
        dates += f" – {date_ru(session.return_date)} {session.return_date.year}"
    baggage = BAGGAGE_LABELS.get(session.baggage_mode, "Любой багаж")
    lines = [f"<b>{route}</b>", dates, f"{session.adults} пасс. · {baggage}"]
    filters = session.criteria.describe()
    if filters:
        lines.append("")
        lines.extend(f"• {escape(item)}" for item in filters)
    return "\n".join(lines)


def _recent_label(q: Query, today: date) -> str:
    when = dates(q).replace(" – ", "–")
    if q.return_date and q.return_date.year != q.depart.year:
        when = f"{q.depart:%d.%m}–{q.return_date:%d.%m.%y}"
    elif q.depart.year != today.year:
        when += f" {q.depart.year}"
    suffix = " · " + when + (f" ×{q.adults}" if q.adults > 1 else "")
    prefix = "↻ " if q.depart < today else ""
    # На узкой кнопке важны оба города и даты. Длинные названия заменяем кодами аэропортов.
    cities = route(q)
    if len(prefix + cities + suffix) > 36:
        cities = route(q, short=True)
    if len(prefix + cities + suffix) > 36:
        cities = q.origin + (" ⇄ " if q.return_date else " → ") + q.destination
    return prefix + cities + suffix


def full_keyboard(dialog_id: str, *, edit_filters: bool = False) -> list[list[tuple[str, str]]]:
    rows = [[_edit_filters_button(dialog_id)]] if edit_filters else []
    rows.append([("⬅️ К сводке", f"list:{dialog_id}:compact"), ("🔎 Новый поиск", f"new:{dialog_id}")])
    return rows


class Dialog:
    def __init__(
        self,
        sessions: dict[int | str, Session] | None = None,
        store: ResultStore | None = None,
        today: Callable[[], date] | None = None,
        subs: SubscriptionStore | None = None,
        billing: Any | None = None,
    ):
        self.sessions: dict[int | str, Session] = sessions if sessions is not None else {}
        self.store: ResultStore = store if store is not None else ResultStore()
        self.today: Callable[[], date] = today if today is not None else date.today
        self.subs: SubscriptionStore | None = subs
        self.billing = billing
        if self.subs is not None:
            self.store.on_search = self.subs.remember_search

    def start_menu(self, chat_id: int | str) -> Reply:
        self.sessions[chat_id] = Session(step=Step.MENU)
        rows: list[list[tuple[str, str]]] = [
            [("Найти билеты", "menu:go")],
            [HISTORY_BUTTON],
        ]
        if self.billing is not None:
            rows.append([("Отслеживания", "menu:track"), ("Подписки", "pay:menu")])
        else:
            rows.append([("Отслеживания", "menu:track")])
        rows.append([("Настройки", "settings:open"), ("Помощь", "menu:help")])
        return Reply(
            text=MENU_TEXT,
            surface="home",
            keyboard=rows,
        )

    @staticmethod
    def _help_reply(answer: str | None = None) -> Reply:
        return Reply(text=HELP, answer=answer, keyboard=[
            [("Найти билеты", "menu:go")],
            [HISTORY_BUTTON],
            [("Настройки", "settings:open"), ("В меню", "menu:menu")],
        ])

    def _recent_searches(self, chat_id: int | str, action: str = "list", value: str = "") -> Reply:
        """Кнопка ссылается на запись своего чата, а не на позицию в меняющемся списке."""
        try:
            if action == "confirm":
                session = self.sessions.get(chat_id)
                if (self.subs is None or session is None or session.dialog_id != value
                        or session.clear_through_id is None):
                    return Reply(answer="Подтверждение устарело. Откройте историю заново.")
                self.subs.clear_searches(int(chat_id), session.clear_through_id)
                session.clear_through_id = None
            entries = self.subs.recent_searches(int(chat_id)) if self.subs else []
        except sqlite3.Error:
            log.exception("История поиска недоступна")
            return Reply(text="История поиска временно недоступна. Попробуйте позже.",
                         keyboard=[[HISTORY_BUTTON], [("В меню", "menu:menu")]])

        if action == "open":
            for index, entry in enumerate(entries):
                if str(entry.id) == value:
                    session = self._load_parameters(chat_id, entry.query, entry.baggage_mode, entry.criteria)
                    session.history_page = index // RECENT_PAGE_SIZE
                    if entry.query.depart < self.today():
                        return self._new_departure(session)
                    return self._baggage_reply(session, edit=True)
            return Reply(text="Этого поиска уже нет в истории. Откройте обновлённый список.",
                         keyboard=[[HISTORY_BUTTON]], edit=True)

        page = int(value) if action in {"page", "clear"} and re.fullmatch(r"[0-9]", value) else 0
        session = self.sessions[chat_id] = Session()
        if action == "clear" and entries:
            session.clear_through_id = entries[0].id
            return Reply(
                text="<b>Очистить историю поиска?</b>\nУдалю все запросы из списка. Подписки и история цен сохранятся.",
                keyboard=[[("Да, очистить", f"recent:confirm:{session.dialog_id}")],
                          [("Отмена", f"recent:page:{page}")]], edit=True,
            )
        return self._recent_list(entries, page, edit=action != "list", cleared=action == "confirm")

    def _recent_list(self, entries: list[RecentSearch], page: int, *, edit: bool, cleared: bool) -> Reply:
        if not entries:
            title = "История поиска очищена" if cleared else "История поиска пока пуста"
            return Reply(text=f"<b>{title}</b>\nЗдесь появятся маршруты, которые вы искали.",
                         keyboard=[[("Найти билеты", "menu:go")], [("В меню", "menu:menu")]], edit=edit)

        last_page = (len(entries) - 1) // RECENT_PAGE_SIZE
        page = min(page, last_page)
        start = page * RECENT_PAGE_SIZE
        visible = entries[start:start + RECENT_PAGE_SIZE]
        today = self.today()
        title = "<b>История поиска</b>" + (f" · {page + 1} из {last_page + 1}" if last_page else "")
        text = title + "\nВыберите поездку, чтобы проверить даты и изменить условия перед поиском."
        if any(item.query.depart < today for item in visible):
            text += "\n↻ Дата вылета прошла. Можно выбрать новую."
        rows = [[(_recent_label(item.query, today), f"recent:open:{item.id}")] for item in visible]
        nav = []
        if page:
            nav.append(("‹ Новее", f"recent:page:{page - 1}"))
        if page < last_page:
            nav.append(("Раньше ›", f"recent:page:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([("В меню", "menu:menu"), ("Очистить историю", f"recent:clear:{page}")])
        return Reply(text=text, keyboard=rows, edit=edit)

    def _new_departure(self, session: Session) -> Reply:
        session.step = Step.DATE
        return self._prompt(session, edit=True, error="Дата вылета уже прошла. Маршрут и условия сохранены.")

    def _dates_valid(self, session: Session) -> bool:
        return (session.depart is not None and session.depart >= self.today()
                and (session.return_date is None or session.return_date >= session.depart))

    def _start_search(self, chat_id: int | str) -> Reply:
        session = Session(step=Step.ORIGIN, dialog_id=secrets.token_hex(6))
        self.sessions[chat_id] = session
        return self._prompt(session)

    def _prompt(self, session: Session, *, edit: bool = False, error: str = "",
                suggestions: list[tuple[str, str]] | None = None) -> Reply:
        sid = session.dialog_id
        prompts = {
            Step.ORIGIN: "<b>Откуда летим?</b>\nНапример, Самара или KUF.",
            Step.DEST: "<b>Куда летим?</b>\nНапример, Ереван или EVN.",
            Step.DATE: "<b>Когда вылет?</b>\nВведите дату, например 18.12.",
            Step.TRIP: "<b>Нужен обратный билет?</b>",
            Step.RETURN_DATE: "<b>Когда обратно?</b>\nВведите дату, например 20.12.",
        }
        rows = [[item] for item in (suggestions or [])]
        if session.step == Step.ORIGIN and not suggestions:
            rows.append([HISTORY_BUTTON])
        if session.step == Step.TRIP:
            if session.return_date and session.depart and session.return_date >= session.depart:
                rows.append([(f"Обратно {date_ru(session.return_date)}", f"trip:{sid}:keep")])
            rows.append([("Только туда", f"trip:{sid}:one"), ("Туда и обратно", f"trip:{sid}:rt")])
        nav = []
        if session.history_page is not None and session.step == Step.DATE:
            if self._dates_valid(session):
                nav.append(("К параметрам", f"back:{sid}"))
        elif session.step != Step.ORIGIN:
            nav.append(("Назад", f"back:{sid}"))
        nav.append(("К истории" if session.history_page is not None else "Отмена", f"cancel:{sid}"))
        rows.append(nav)
        prompt = prompts[session.step]
        if session.step in {Step.DATE, Step.RETURN_DATE} and session.origin and session.destination:
            route = f"{escape(city_name(session.origin))} → {escape(city_name(session.destination))}"
            prompt = f"{route}\n{prompt}"
        return Reply(text=f"{escape(error)}\n\n{prompt}" if error else prompt,
                     keyboard=rows, edit=edit)

    def _baggage_reply(self, session: Session, *, edit: bool = False) -> Reply:
        sid = session.dialog_id
        count = len(session.criteria.describe())
        nav = ([("К истории", f"cancel:{sid}"), ("В меню", "menu:menu")] if session.history_page is not None
               else [("Назад", f"back:{sid}"), ("Отмена", f"cancel:{sid}")])
        return Reply(
            text=_baggage_text(session),
            keyboard=[
                [("Найти билеты", f"search:{sid}")],
                [("Изменить даты", f"editdate:{sid}"), (f"Пассажиры · {session.adults}", f"pax:{sid}:menu")],
                [("Багаж", f"baggage:{sid}"), (f"Фильтры · {count}" if count else "Фильтры", f"adv:{sid}:menu")],
                nav,
            ],
            edit=edit,
        )

    def _search_request(self, session: Session) -> SearchRequest:
        assert session.origin and session.destination and session.depart
        session.step = Step.SEARCHING
        return SearchRequest(
            Query(session.origin, session.destination, session.depart, session.adults,
                  session.currency, session.return_date),
            session.baggage_mode,
            session.criteria,
        )

    def _load_parameters(self, chat_id: int | str, query: Query, baggage: str,
                         criteria: SearchCriteria, step: Step = Step.BAGGAGE) -> Session:
        session = Session(step=step, origin=query.origin, destination=query.destination,
                          depart=query.depart, return_date=query.return_date, adults=query.adults,
                          baggage_mode=baggage, criteria=criteria, dialog_id=secrets.token_hex(6),
                          currency=query.currency)
        self.sessions[chat_id] = session
        return session

    def _adv_menu_reply(self, session: Session) -> Reply:
        cancel = "К истории" if session.history_page is not None else "Отменить поиск"
        if session.return_result_id:
            cancel = "К результатам"
        return Reply(
            text="<b>Фильтры</b>\n" + _baggage_text(session),
            keyboard=[
                [("Багаж", f"baggage:{session.dialog_id}"), ("🔀 Пересадки", f"adv:{session.dialog_id}:s_tr")],
                [("⏱ Время в пути", f"adv:{session.dialog_id}:s_dur")],
                [("🛫 Время вылета", f"adv:{session.dialog_id}:s_dp")],
                [("🛬 Время прилёта", f"adv:{session.dialog_id}:s_ap")],
                [("⚖️ Баланс цены и времени", f"adv:{session.dialog_id}:s_hc")],
                [("🧹 Сбросить всё", f"adv:{session.dialog_id}:reset_all")],
                [("✅ Готово", f"adv:{session.dialog_id}:done")],
                [(cancel, f"cancel:{session.dialog_id}")],
            ],
            edit=True,
        )

    def _adv_transfers_reply(self, session: Session) -> Reply:
        return Reply(
            text="🔀 <b>Сколько пересадок допустимо?</b>",
            keyboard=[
                [("✈️ Только прямые", f"adv:{session.dialog_id}:tr_0")],
                [("До 1 пересадки", f"adv:{session.dialog_id}:tr_1")],
                [("До 2 пересадок", f"adv:{session.dialog_id}:tr_2")],
                [("Не важно", f"adv:{session.dialog_id}:tr_any")],
                [("⬅️ Назад", f"adv:{session.dialog_id}:menu")],
            ],
            edit=True,
        )

    def _adv_duration_reply(self, session: Session) -> Reply:
        return Reply(
            text="⏱ <b>Максимальное время в пути</b>",
            keyboard=[
                [("До 8 ч", f"adv:{session.dialog_id}:dur_8")],
                [("До 15 ч", f"adv:{session.dialog_id}:dur_15")],
                [("До 24 ч", f"adv:{session.dialog_id}:dur_24")],
                [("Не важно", f"adv:{session.dialog_id}:dur_any")],
                [("⬅️ Назад", f"adv:{session.dialog_id}:menu")],
            ],
            edit=True,
        )

    def _adv_depart_reply(self, session: Session) -> Reply:
        labels = {
            "morning": "🌅 утро 06–12",
            "day": "☀️ день 12–18",
            "evening": "🌆 вечер 18–24",
            "night": "🌙 ночь 00–06",
        }
        rows: list[list[tuple[str, str]]] = []
        for part in DAY_PARTS:
            lbl = labels.get(part, part)
            if part in session.criteria.depart_parts:
                lbl = f"✅ {lbl}"
            rows.append([(lbl, f"adv:{session.dialog_id}:dp_{part}")])
        rows.append([("Не важно", f"adv:{session.dialog_id}:dp_any")])
        rows.append([("⬅️ Назад", f"adv:{session.dialog_id}:menu")])
        return Reply(text="🛫 <b>Когда вылетать?</b>\nМожно выбрать несколько вариантов", keyboard=rows, edit=True)

    def _adv_arrive_reply(self, session: Session) -> Reply:
        labels = {
            "morning": "🌅 утро 06–12",
            "day": "☀️ день 12–18",
            "evening": "🌆 вечер 18–24",
            "night": "🌙 ночь 00–06",
        }
        rows: list[list[tuple[str, str]]] = []
        for part in DAY_PARTS:
            lbl = labels.get(part, part)
            if part in session.criteria.arrive_parts:
                lbl = f"✅ {lbl}"
            rows.append([(lbl, f"adv:{session.dialog_id}:ap_{part}")])
        rows.append([("Не важно", f"adv:{session.dialog_id}:ap_any")])
        rows.append([("⬅️ Назад", f"adv:{session.dialog_id}:menu")])
        return Reply(text="🛬 <b>Когда прилетать?</b>\nМожно выбрать несколько вариантов", keyboard=rows, edit=True)

    def _adv_balance_reply(self, session: Session) -> Reply:
        text = (
            "⚖️ <b>Баланс цены и времени</b>\n\n"
            "По умолчанию в сводке показывается «Золотая середина» — билет чуть дороже самого дешёвого (до 30%), но заметно быстрее или с багажом.\n\n"
            "Если задать стоимость часа, считаю цену плюс стоимость часа в пути и показываю карточку «Лучший баланс»."
        )
        keyboard = [
            [("500 ₽/ч", f"adv:{session.dialog_id}:hc_500")],
            [("1000 ₽/ч", f"adv:{session.dialog_id}:hc_1000")],
            [("2000 ₽/ч", f"adv:{session.dialog_id}:hc_2000")],
            [("Выключить", f"adv:{session.dialog_id}:hc_off")],
            [("⬅️ Назад", f"adv:{session.dialog_id}:menu")],
        ]
        return Reply(text=text, keyboard=keyboard, edit=True)

    def _on_adv_callback(self, session: Session, value: str) -> Reply:
        if value == "menu":
            return self._adv_menu_reply(session)
        if value == "s_tr":
            return self._adv_transfers_reply(session)
        if value == "s_dur":
            return self._adv_duration_reply(session)
        if value == "s_dp":
            return self._adv_depart_reply(session)
        if value == "s_ap":
            return self._adv_arrive_reply(session)
        if value == "s_hc":
            return self._adv_balance_reply(session)
        if value in {"reset", "reset_all"}:
            session.criteria = SearchCriteria()
            if value == "reset_all":
                session.baggage_mode = "any"
            return self._adv_menu_reply(session)
        if value == "done":
            return self._baggage_reply(session, edit=True)

        if value == "tr_any":
            session.criteria = replace(session.criteria, max_transfers=None)
            return self._adv_menu_reply(session)
        if value.startswith("tr_"):
            try:
                num = int(value.removeprefix("tr_"))
                if num in ALLOWED_MAX_TRANSFERS:
                    session.criteria = replace(session.criteria, max_transfers=num)
                    return self._adv_menu_reply(session)
            except ValueError:
                pass
            return self._adv_menu_reply(session)

        if value == "dur_any":
            session.criteria = replace(session.criteria, max_duration_hours=None)
            return self._adv_menu_reply(session)
        if value.startswith("dur_"):
            try:
                hours = int(value.removeprefix("dur_"))
                if hours in (8, 15, 24):
                    session.criteria = replace(session.criteria, max_duration_hours=hours)
                    return self._adv_menu_reply(session)
            except ValueError:
                pass
            return self._adv_menu_reply(session)

        if value == "dp_any":
            session.criteria = replace(session.criteria, depart_parts=frozenset())
            return self._adv_depart_reply(session)
        if value.startswith("dp_"):
            part = value.removeprefix("dp_")
            if part in ALLOWED_DAY_PARTS:
                cur = set(session.criteria.depart_parts)
                if part in cur:
                    cur.remove(part)
                else:
                    cur.add(part)
                session.criteria = replace(session.criteria, depart_parts=frozenset(cur))
                return self._adv_depart_reply(session)
            return self._adv_menu_reply(session)

        if value == "ap_any":
            session.criteria = replace(session.criteria, arrive_parts=frozenset())
            return self._adv_arrive_reply(session)
        if value.startswith("ap_"):
            part = value.removeprefix("ap_")
            if part in ALLOWED_DAY_PARTS:
                cur = set(session.criteria.arrive_parts)
                if part in cur:
                    cur.remove(part)
                else:
                    cur.add(part)
                session.criteria = replace(session.criteria, arrive_parts=frozenset(cur))
                return self._adv_arrive_reply(session)
            return self._adv_menu_reply(session)

        if value in ("hc_off", "hc_any"):
            session.criteria = replace(session.criteria, hour_cost=None)
            return self._adv_menu_reply(session)
        if value.startswith("hc_"):
            try:
                cost = int(value.removeprefix("hc_"))
                if cost in (500, 1000, 2000):
                    session.criteria = replace(session.criteria, hour_cost=cost)
                    return self._adv_menu_reply(session)
            except ValueError:
                pass
            return self._adv_menu_reply(session)

        return self._adv_menu_reply(session)

    def _sug_code(self, sugg: str) -> str:
        try:
            return to_iata(sugg)
        except Exception:
            return sugg[:10]

    def _expired_reply(self, result_id: str = "", params: tuple[Query, str, SearchCriteria] | None = None) -> Reply:
        if params:
            query = params[0]
            route = f"{escape(city_name(query.origin))} → {escape(city_name(query.destination))}"
            dates = date_ru(query.depart)
            if query.return_date:
                dates += f" – {date_ru(query.return_date)}"
            return Reply(
                text=f"Цены устарели. <b>{route}</b> · {dates}",
                keyboard=[[("Проверить цены снова", f"repeat:{result_id}"),
                           ("Изменить даты", f"dates:{result_id}")], [HISTORY_BUTTON]],
                answer="Результаты устарели",
            )
        return Reply(text="Результаты устарели. Выберите поездку из истории или начните новый поиск.",
                     keyboard=[[HISTORY_BUTTON], [("Найти билеты", "menu:go")]], answer="Результаты устарели")

    def _result(self, chat_id: int | str, result_id: str) -> SearchSnapshot | None:
        snap = self.store.get(chat_id)
        if snap is None:
            return None
        if snap.result_id == result_id:
            return snap
        session = self.sessions.get(chat_id)
        if (snap.result_id is None and session is not None and session.step == Step.DONE
                and session.dialog_id == result_id and session.baggage_mode == snap.baggage_mode
                and session.criteria == snap.criteria
                and session.currency == snap.query.currency
                and (session.origin, session.destination, session.depart, session.return_date, session.adults)
                == (snap.query.origin, snap.query.destination, snap.query.depart,
                    snap.query.return_date, snap.query.adults)):
            return snap
        return None

    def _ticket_reply(self, snap: SearchSnapshot, result_id: str, offer: Offer | None, *, edit: bool) -> Reply:
        if offer is None:
            return Reply(text="Этот вариант больше недоступен.",
                         keyboard=[[("К результатам", f"list:{result_id}:compact")]], edit=edit)
        rows = []
        if offer.url and offer.url.startswith(("https://", "http://")):
            label = "К билету" if offer.url_is_direct else f"Результаты · {site_label(offer.site)}"
            rows.append([(label, offer.url)])
        rows.extend([
            [("К результатам", f"list:{result_id}")],
            [("Следить за ценой маршрута", f"track:{result_id}")],
        ])
        return Reply(text=format_details(offer, snap.query, show_link=False), keyboard=rows, edit=edit,
                     surface="ticket", result_id=result_id, offer=offer)

    def _subscription_lines(self, sub: Subscription) -> list[str]:
        route = f"{escape(city_name(sub.origin))} → {escape(city_name(sub.destination))}"
        dates = date_ru(sub.depart)
        if sub.return_date:
            dates += f" – {date_ru(sub.return_date)}"
        lines = [f"<b>{route}</b> · {dates}", f"{sub.adults} пасс."]
        if sub.flight_filter:
            lines.append("Только вылет в " + escape(sub.flight_filter[:5]))
        filters = sub.criteria.describe()
        if sub.baggage_mode in BAGGAGE_LABELS:
            filters.insert(0, BAGGAGE_LABELS[sub.baggage_mode])
        if filters:
            lines.append(escape(" · ".join(filters)))
        assert self.subs is not None
        observation = self.subs.last_price(sub.id)
        if observation is not None:
            price, currency, observed_at = observation
            lines.append(f"Последняя найденная цена <b>{money(price, currency)}</b> · {self._time_ago(observed_at)}")
        elif sub.last_checked_at is None:
            lines.append("Жду первой проверки")
        else:
            lines.append("Пока нет подходящих вариантов")
        if sub.last_checked_at and (not observation or sub.last_checked_at > observation[2]):
            lines.append(f"Проверено {self._time_ago(sub.last_checked_at)}")
        if sub.min_price is not None:
            lines.append(f"Минимум за всё время {money(sub.min_price, 'RUB')}")
        if sub.threshold is not None:
            lines.append(f"Бюджет до {money(sub.threshold, 'RUB')}")
        return lines

    @staticmethod
    def _time_ago(timestamp: float) -> str:
        minutes = max(0, int((time.time() - timestamp) // 60))
        if minutes < 1:
            return "только что"
        if minutes < 60:
            return f"{minutes} мин назад"
        if minutes < 1440:
            return f"{minutes // 60} ч назад"
        return f"{minutes // 1440} дн. назад"

    def _my_subscriptions(self, chat_id: int | str) -> list[Reply]:
        subs = self.subs.list_active(int(chat_id)) if self.subs else []
        rows = [[("Найти билеты", "menu:go")], [("В меню", "menu:menu")]]
        if not subs:
            text = ("Отслеживание недоступно." if self.subs is None
                    else "<b>Пока нет отслеживаний</b>\nНайдите маршрут и нажмите «Следить за ценой».")
            return [Reply(text=text, keyboard=rows)]
        blocks = ["\n".join(self._subscription_lines(sub)) for sub in subs]
        for sub in reversed(subs):
            route = f"{city_name(sub.origin)} → {city_name(sub.destination)}"
            scope = " · " + sub.flight_filter[:5] if sub.flight_filter else ""
            rows.insert(0, [(f"{route} · {date_ru(sub.depart)}{scope}", f"sub:{sub.id}")])
        return [Reply(text="🔔 <b>Мои отслеживания</b>\n\n" + "\n\n".join(blocks), keyboard=rows)]

    def _owned_subscription(self, chat_id: int | str, sub_id: str) -> Subscription | None:
        if self.subs is None or not sub_id.isdecimal() or len(sub_id) > 18:
            return None
        sub = self.subs.get(int(sub_id))
        return sub if sub is not None and sub.chat_id == int(chat_id) else None

    def _subscription_reply(self, sub: Subscription, *, answer: str | None = None, edit: bool = False) -> Reply:
        sid = sub.id
        lines = self._subscription_lines(sub)
        lines.append(f"Уведомления · {NOTIFICATION_MODES[sub.notification_mode]}")
        show_trip_pass_btn = False
        if self.billing is not None:
            from .billing import _fmt_date

            ent = self.billing.active_entitlement_for_sub(sid)
            if ent is not None:
                credits = f" · глубоких поисков: {ent.deep_credits}" if ent.deep_credits > 0 else ""
                lines.append(f"✨ Trip Pass активен до {_fmt_date(ent.valid_until)}{credits}")
            elif self.billing.active_b2b_for_user(sub.chat_id) is None:
                show_trip_pass_btn = True
        rows = [[("Изменить бюджет" if sub.threshold is not None else "Задать бюджет", f"thr:{sid}")]]
        if sub.threshold is not None:
            rows[0].append(("Убрать бюджет", f"clearbudget:{sid}"))
        rows.append([("Режим уведомлений", f"submodes:{sid}"), ("История цен", f"hist:sub:{sid}")])
        if show_trip_pass_btn:
            rows.append([("✨ Trip Pass · 100 ⭐", f"pay:sub:{sid}")])
        rows.extend([
            [("Отключить отслеживание", f"unsub:{sid}")],
            [("Мои отслеживания", "menu:track")],
        ])
        return Reply(text="\n".join(lines), keyboard=rows, answer=answer, edit=edit)

    def _subscription_action(self, chat_id: int | str, action: str, sid: str, value: str) -> list[Reply]:
        if self.subs is None:
            return [Reply(text="Отслеживание недоступно", answer="Отслеживание недоступно")]
        sub = self._owned_subscription(chat_id, sid)
        if sub is None:
            return [Reply(text="Подписка не найдена", answer="Подписка не найдена",
                          keyboard=[[("Мои отслеживания", "menu:track")]])]
        if action == "restore":
            restore_limit = MAX_SUBSCRIPTIONS
            if self.billing is not None:
                from .billing import tier_for_plan

                user_tier = self.billing.effective_for_user(int(chat_id))
                if sub.flight_filter and not user_tier.allow_flight_filter:
                    sub_tier = self.billing.effective_for_sub(sub.id, int(chat_id))
                    if not sub_tier.allow_flight_filter:
                        return [Reply(
                            text="Слежение за конкретным рейсом доступно в Trip Pass (100 ⭐).",
                            keyboard=[[("✨ Trip Pass · 100 ⭐", f"pay:sub:{sid}")],
                                      [("Мои отслеживания", "menu:track")]],
                        )]
                free_cap = tier_for_plan("free", settings=self.billing.s).trip_cap
                restore_limit = free_cap + self.billing.paid_personal_slots(int(chat_id))
            if self.subs.restore(sub.id, int(chat_id), self.today(), restore_limit):
                return [self._subscription_reply(sub, answer="Отслеживание восстановлено", edit=True)]
            return [Reply(text="Не удалось вернуть отслеживание. Проверьте свободное место и даты.",
                          keyboard=[[("Мои отслеживания", "menu:track")]])]
        if not sub.active:
            return [Reply(text="Отслеживание отключено.",
                          keyboard=[[("Вернуть отслеживание", f"restore:{sid}")]])]
        if action == "sub":
            return [self._subscription_reply(sub)]
        if action == "unsub":
            if not self.subs.deactivate(sub.id, int(chat_id)):
                return [Reply(answer="Отслеживание уже отключено")]
            route = f"{escape(city_name(sub.origin))} → {escape(city_name(sub.destination))}"
            return [Reply(text=f"Отслеживание отключено · <b>{route}</b>",
                          answer="Отслеживание отключено",
                          keyboard=[[("Вернуть отслеживание", f"restore:{sid}")],
                                    [("Мои отслеживания", "menu:track")]])]
        if action == "submodes":
            rows = [[(f"✓ {label}" if mode == sub.notification_mode else label, f"submode:{sid}:{mode}")]
                    for mode, label in NOTIFICATION_MODES.items()]
            rows.append([("Назад", f"sub:{sid}")])
            return [Reply(text="<b>Какие уведомления присылать?</b>", keyboard=rows, edit=True)]
        if action == "thr" or (action == "submode" and value == "budget" and sub.threshold is None):
            session = Session(step=Step.THRESHOLD, threshold_sub_id=sub.id,
                              threshold_mode="budget" if action == "submode" else None)
            self.sessions[chat_id] = session
            return [Reply(text="<b>Какой у вас бюджет?</b>\nНапишите сумму в рублях, например 45 000.",
                          keyboard=[[("Отмена", f"cancel:{session.dialog_id}")]])]
        if action == "clearbudget":
            self.subs.set_threshold(sub.id, int(chat_id), None)
            answer = "Бюджет убран"
        elif action == "submode":
            if not self.subs.set_notification_mode(sub.id, int(chat_id), value):
                return [Reply(answer="Этот режим недоступен")]
            answer = "Режим сохранён"
        else:
            return []
        updated = self.subs.get(sub.id)
        return [self._subscription_reply(updated, answer=answer, edit=True)] if updated else []

    def _on_track_callback(self, chat_id: int | str, snap: SearchSnapshot,
                           selected: Offer | None = None) -> list[Reply]:
        if self.subs is None:
            return [Reply(answer="Отслеживание недоступно")]

        pin = flight_filter(selected) if selected else ""
        if selected and (not pin or bool(snap.query.return_date) != bool(selected.back)):
            return [Reply(text="Для этого вылета мало данных. Можно следить за маршрутом.")]
        active_subs = self.subs.list_active(int(chat_id))
        existing = next(
            (
                s
                for s in active_subs
                if (
                    s.origin == snap.query.origin
                    and s.destination == snap.query.destination
                    and s.depart == snap.query.depart
                    and s.return_date == snap.query.return_date
                    and s.adults == snap.query.adults
                    and s.baggage_mode == snap.baggage_mode
                    and s.criteria == snap.criteria
                    and s.flight_filter == pin
                )
            ),
            None,
        )
        if existing is None and self.billing is not None:
            import json as _json

            from .billing import (
                flight_filter_paywall_text,
                tier_for_plan,
                trip_paywall_text,
            )
            from .subscriptions import criteria_to_json

            uid = int(chat_id)
            user_tier = self.billing.effective_for_user(uid)
            draft_json = _json.dumps(
                {
                    "origin": snap.query.origin,
                    "destination": snap.query.destination,
                    "depart": snap.query.depart.isoformat(),
                    "return_date": snap.query.return_date.isoformat() if snap.query.return_date else None,
                    "adults": snap.query.adults,
                    "currency": snap.query.currency,
                    "baggage_mode": snap.baggage_mode,
                    "criteria": criteria_to_json(snap.criteria),
                    "flight_filter": pin,
                },
                ensure_ascii=False,
            )
            if pin and not user_tier.allow_flight_filter:
                order = self.billing.create_order(uid, "trip_solo", draft_json=draft_json)
                label = f"{city_name(snap.query.origin)} → {city_name(snap.query.destination)}, {date_ru(snap.query.depart)}"
                rows = [[("✨ Trip Pass · 100 ⭐", f"pay:ord:{order.id}")]]
                if self.billing.b2b_enabled():
                    rows.append([("🏢 Для туров и каналов", "pay:b2b:info")])
                rows.append([("🔔 Мои отслеживания", "menu:track")])
                return [Reply(text=flight_filter_paywall_text(label), keyboard=rows)]
            free_cap = tier_for_plan("free", settings=self.billing.s).trip_cap
            allowed_cap = free_cap + self.billing.paid_personal_slots(uid)
            if len(active_subs) >= allowed_cap:
                order = self.billing.create_order(uid, "trip_solo", draft_json=draft_json)
                first = active_subs[0]
                active_route = f"{city_name(first.origin)} → {city_name(first.destination)}"
                rows = [[("✨ Trip Pass · 100 ⭐", f"pay:ord:{order.id}")]]
                if self.billing.b2b_enabled():
                    rows.append([("🏢 Для туров и каналов", "pay:b2b:info")])
                rows.append([("🔔 Мои отслеживания", "menu:track")])
                return [Reply(text=trip_paywall_text(active_route), keyboard=rows)]
        elif existing is None and len(active_subs) >= MAX_SUBSCRIPTIONS:
            return [
                Reply(
                    text=f"⚠️ Лимит отслеживаний: {MAX_SUBSCRIPTIONS}. Отключите ненужное, чтобы добавить новое.",
                    keyboard=[[("🔔 Мои отслеживания", "menu:track")]],
                )
            ]

        now = time.time()
        if existing is not None:
            sub = existing
            already_exists = True
        else:
            sub = self.subs.create(
                int(chat_id),
                snap.query,
                snap.baggage_mode,
                snap.criteria,
                now=now,
                flight_filter=pin,
            )
            already_exists = False

        matching_offers = [
            o
            for r in snap.results
            for o in r.offers
            if o.price is not None and o.currency == snap.query.currency
            and (not pin or flight_filter(o) == pin)
        ]
        best_offer = min(matching_offers, key=lambda o: o.price) if matching_offers else None

        if best_offer is not None and (not already_exists or self.subs.first_price(sub.id) is None):
            self.subs.record_price(
                sub.id,
                best_offer.price,
                best_offer.currency,
                best_offer.offer_id or None,
                now,
                initial_card=Notice("", Change(snap.query, best_offer)).dumps(),
            )
            sub = self.subs.get(sub.id) or sub

        reply = self._subscription_reply(sub, answer="Отслеживание уже включено" if already_exists
                                         else "Отслеживание включено")
        subject = ("вылета в " + clock(selected)) if selected else "маршрута"
        title = ("Уже слежу" if already_exists else "Слежу") + " за ценой " + subject
        reply.text = f"🔔 <b>{title}</b>\n\n{reply.text}"
        return [reply]

    def _on_hist_callback(self, chat_id: int | str, parts: list[str]) -> list[Reply | HistoryRequest]:
        if len(parts) >= 3 and parts[1] == "sub":
            sub_id_str = parts[2]
            if self.subs is not None:
                try:
                    sub = self.subs.get(int(sub_id_str))
                    if sub is not None and sub.chat_id == int(chat_id):
                        return [HistoryRequest(query=sub.query(), subscription_id=sub.id)]
                except (ValueError, TypeError):
                    pass
            return [Reply(text="Пока мало данных по этому маршруту, загляните позже")]

        result_id = parts[1] if len(parts) == 2 else ""
        params = self.store.parameters(chat_id, result_id)
        if params:
            return [HistoryRequest(query=params[0])]
        snap = self._result(chat_id, result_id)
        if snap:
            return [HistoryRequest(query=snap.query)]
        return [self._expired_reply()]

    def on_callback(self, chat_id: int | str, data: str) -> list[Reply | SearchRequest | HistoryRequest]:
        if data == "menu:go":
            return [self._start_search(chat_id)]
        if data == "menu:history":
            return [self._recent_searches(chat_id)]
        if data == "menu:track":
            return self._my_subscriptions(chat_id)
        if data == "menu:help":
            return [self._help_reply(answer="Помощь")]
        if data == "menu:menu":
            return [self.start_menu(chat_id)]

        parts = data.split(":")
        action = parts[0]
        sub_id_or_dialog_id = parts[1] if len(parts) > 1 else ""
        value = parts[2] if len(parts) > 2 else ""

        if action == "recent" and len(parts) == 3 and parts[1] in {"open", "page", "clear", "confirm"}:
            return [self._recent_searches(chat_id, parts[1], value)]

        if action in {"sub", "unsub", "restore", "thr", "clearbudget", "submodes", "submode"}:
            return self._subscription_action(chat_id, action, sub_id_or_dialog_id, value)

        if action == "hist":
            return self._on_hist_callback(chat_id, parts)

        if action in {"track", "pin", "deep", "more", "full", "list", "filters", "ticket", "repeat", "dates", "relax"}:
            result_id = sub_id_or_dialog_id
            params = self.store.parameters(chat_id, result_id)
            snap = self._result(chat_id, result_id)
            if params is None and snap is not None:
                params = (snap.query, snap.baggage_mode, snap.criteria)
            if action in {"repeat", "dates"} and params:
                query = params[0]
                step = Step.DATE if action == "dates" or query.depart < self.today() else Step.BAGGAGE
                session = self._load_parameters(chat_id, *params, step=step)
                if step == Step.DATE:
                    return [self._prompt(session)]
                return [replace(self._search_request(session), refresh=True)]
            if action == "deep" and params and params[0].depart >= self.today():
                return [DeepSearchRequest(*params, snapshot=snap)]
            if action == "filters" and params:
                session = self._load_parameters(chat_id, *params)
                if snap is not None:
                    session.return_result_id = result_id
                if not self._dates_valid(session):
                    return [self._new_departure(session)]
                if value == "edit":
                    return [self._adv_menu_reply(session)]
                return [self._baggage_reply(session, edit=True)]
            if snap is None:
                return [self._expired_reply(result_id, params)]
            if action == "track":
                return self._on_track_callback(chat_id, snap)
            if action in {"ticket", "pin"}:
                offer = next((o for o in snap.pool if compute_offer_id(o) == value), None)
                if action == "pin" and offer:
                    return self._on_track_callback(chat_id, snap, offer)
                return [self._ticket_reply(snap, result_id, offer, edit=True)]
            if action == "relax":
                session = self._load_parameters(chat_id, snap.query, snap.baggage_mode, snap.criteria)
                if not self._dates_valid(session):
                    return [self._new_departure(session)]
                if value == "bag":
                    session.baggage_mode = "any"
                elif session.criteria.max_transfers == 0:
                    session.criteria = replace(session.criteria, max_transfers=None)
                else:
                    session.criteria = SearchCriteria()
                return [self._search_request(session)]
            return self._result_page(snap, result_id, action, value)

        cb_dialog_id = sub_id_or_dialog_id
        session = self.sessions.get(chat_id)
        if session is None or session.dialog_id != cb_dialog_id:
            return [self._expired_reply()]

        if action == "cancel":
            self.sessions.pop(chat_id, None)
            if session.history_page is not None:
                return [self._recent_searches(chat_id, "page", str(session.history_page))]
            if session.threshold_sub_id is not None:
                return self._subscription_action(chat_id, "sub", str(session.threshold_sub_id), "")
            if session.return_result_id is not None:
                return self.on_callback(chat_id, f"list:{session.return_result_id}")
            return [self.start_menu(chat_id)]

        if action == "sug" and session.step in (Step.ORIGIN, Step.DEST):
            return [self._set_city(session, value)]

        if action == "back":
            if session.history_page is not None and session.step == Step.DATE:
                if self._dates_valid(session):
                    session.step = Step.BAGGAGE
                    return [self._baggage_reply(session, edit=True)]
                return [self._recent_searches(chat_id, "page", str(session.history_page))]
            steps = {
                Step.DEST: Step.ORIGIN, Step.DATE: Step.DEST, Step.TRIP: Step.DATE,
                Step.RETURN_DATE: Step.TRIP,
                Step.BAGGAGE: Step.RETURN_DATE if session.return_date else Step.TRIP,
            }
            if session.step in steps:
                session.step = steps[session.step]
                return [self._prompt(session, edit=True)]

        if action == "trip" and session.step == Step.TRIP:
            if value == "one":
                session.return_date = None
                session.step = Step.BAGGAGE
                return [self._baggage_reply(session, edit=True)]
            if value == "rt":
                session.step = Step.RETURN_DATE
                return [self._prompt(session, edit=True)]
            if (value == "keep" and session.return_date and session.depart
                    and session.return_date >= session.depart):
                session.step = Step.BAGGAGE
                return [self._baggage_reply(session, edit=True)]

        if session.history_page is not None and action in {"search", "bag", "go"}:
            if session.step == Step.SEARCHING:
                return [Reply(answer="Поиск уже идёт.")]
            if session.step == Step.DONE:
                # После отказа по лимиту или завершения поиска старая кнопка лишь открывает новую сводку.
                session = self.sessions[chat_id] = replace(session, step=Step.BAGGAGE, dialog_id=secrets.token_hex(6))
                return [self._baggage_reply(session, edit=True) if self._dates_valid(session)
                        else self._new_departure(session)]
            if session.step != Step.BAGGAGE:
                return [Reply(answer="Сначала проверьте параметры поездки.")]
            if not self._dates_valid(session):
                return [self._new_departure(session)]

        if session.step == Step.BAGGAGE:
            if action == "editdate":
                session.step = Step.DATE
                return [self._prompt(session, edit=True)]
            if action == "search":
                if not self._dates_valid(session):
                    return [self._new_departure(session)]
                if session.return_date and not ROUND_TRIP_SITES:
                    return [Reply(text="Обратные билеты скоро: пока ищу только в одну сторону",
                                  keyboard=[[("Искать только туда", f"go:{session.dialog_id}")],
                                            [("Назад", f"summary:{session.dialog_id}")]], edit=True)]
                return [self._search_request(session)]
            if action == "pax":
                if value in "123456789" and len(value) == 1:
                    session.adults = int(value)
                    return [self._baggage_reply(session, edit=True)]
                rows = [[(str(n), f"pax:{session.dialog_id}:{n}") for n in range(i, i + 3)]
                        for i in (1, 4, 7)]
                rows.append([("Назад", f"summary:{session.dialog_id}")])
                return [Reply(text="<b>Сколько взрослых пассажиров?</b>", keyboard=rows, edit=True)]
            if action == "baggage":
                rows = [[(label, f"bagopt:{session.dialog_id}:{key}")] for key, label in
                        (("with", "С багажом"), ("without", "Без багажа"), ("any", "Любой багаж"))]
                rows.append([("Назад", f"summary:{session.dialog_id}")])
                return [Reply(text="<b>Какой багаж нужен?</b>", keyboard=rows, edit=True)]
            if action == "bagopt" and value in {"any", "with", "without"}:
                session.baggage_mode = value
                return [self._baggage_reply(session, edit=True)]
            if action == "summary":
                return [self._baggage_reply(session, edit=True)]

        if action == "adv":
            if session.step != Step.BAGGAGE:
                return []
            if value == "cancel":
                self.sessions.pop(chat_id, None)
                return [self.start_menu(chat_id)]
            return [self._on_adv_callback(session, value)]

        if action == "bag":
            mode = value if value in {"with", "without", "any"} else "any"
            session.baggage_mode = mode
            if session.return_date is not None and not ROUND_TRIP_SITES:
                return [
                    Reply(
                        text="↔️ Обратные билеты скоро: пока ищу только в одну сторону",
                        keyboard=[
                            [("Искать только туда", f"go:{session.dialog_id}")],
                            [("✖ Отмена", f"cancel:{session.dialog_id}")],
                        ],
                        edit=True,
                    )
                ]
            session.step = Step.SEARCHING
            q = Query(
                origin=session.origin or "",
                destination=session.destination or "",
                depart=session.depart or self.today(),
                adults=session.adults,
                return_date=session.return_date,
            )
            return [
                SearchRequest(
                    query=q,
                    baggage_mode=session.baggage_mode,
                    criteria=session.criteria,
                )
            ]

        if action == "go":
            session.return_date = None
            session.step = Step.SEARCHING
            q = Query(
                origin=session.origin or "",
                destination=session.destination or "",
                depart=session.depart or self.today(),
                adults=session.adults,
                return_date=None,
            )
            return [
                SearchRequest(
                    query=q,
                    baggage_mode=session.baggage_mode,
                    criteria=session.criteria,
                )
            ]

        if action == "new":
            return [self._start_search(chat_id)]

        return []

    def _result_page(self, snap: SearchSnapshot, result_id: str, action: str, value: str) -> list[Reply]:
        if action == "more":
            value = value or "1"
            if not value.isdecimal() or len(value) > 3:
                return [self._expired_reply()]
            page = int(value)
            if page < 1:
                return [self._expired_reply()]
            initial = snap.initial_count if snap.initial_count is not None else len(snap.flat)
            end = initial + (page - 1) * 5
            shown = snap.flat[:initial]
            shown_ids = {o.offer_id for o in shown}
            rest = [o for o in snap.pool if o.offer_id not in shown_ids]
            preceding = rest[:(page - 1) * 5]
            text, new_offers = build_more_report(
                snap.query, snap.pool, shown + preceding, n=5, start_number=end + 1,
            )
            if not new_offers:
                return [Reply(answer="Больше вариантов нет")]
            snap.flat = shown + preceding + new_offers
            snap.shown = len(snap.flat)
            choices = [(str(number), f"ticket:{result_id}:{compute_offer_id(offer)}")
                       for number, offer in enumerate(new_offers, end + 1)]
            rows = [choices[i:i + 3] for i in range(0, len(choices), 3)]
            navigation = [("К сводке", f"list:{result_id}:compact")]
            if page > 1:
                navigation.append(("Назад", f"more:{result_id}:{page - 1}"))
            if len(rest) > page * 5:
                navigation.append(("Дальше", f"more:{result_id}:{page + 1}"))
            return [Reply(text=text, keyboard=rows + [navigation, [("По всем продавцам", f"deep:{result_id}")]],
                          edit=True, surface="more", result_id=result_id, page=page)]
        if action not in {"list", "full"}:
            return []
        if action == "full" or (value != "compact" and snap.view == "full"):
            chunks, flat = build_report(snap.query, snap.results, baggage_mode=snap.baggage_mode,
                                        dropped=snap.dropped_baggage)
            snap.flat = flat
            snap.shown = len(flat)
            snap.view = "full"
            rows = full_keyboard(result_id, edit_filters=not flat and any(r.ok for r in snap.results))
        else:
            chunks, flat, pool = build_compact_report(
                snap.query, snap.results, snap.criteria, baggage_mode=snap.baggage_mode,
                dropped_baggage=snap.dropped_baggage, dropped_criteria=snap.dropped_criteria,
            )
            snap.view = "compact"
            snap.flat, snap.pool, snap.initial_count = flat, pool, len(flat)
            snap.shown = len(flat)
            rows = compact_keyboard(result_id, has_more=len(pool) > len(flat), offers=flat,
                                    empty=not flat, dropped_baggage=snap.dropped_baggage,
                                    dropped_criteria=snap.dropped_criteria,
                                    direct_only=snap.criteria.max_transfers == 0)
        return [Reply(text=chunk, keyboard=rows if i == len(chunks) - 1 else None, edit=len(chunks) == 1,
                      surface="board" if len(chunks) == 1 and snap.view == "compact" and snap.flat else "",
                      result_id=result_id)
                for i, chunk in enumerate(chunks)]

    def _set_city(self, session: Session, text: str) -> Reply:
        try:
            iata = to_iata(text)
            if session.step == Step.ORIGIN:
                session.origin = iata
                session.step = Step.DEST
            else:
                if iata == session.origin:
                    raise ParseError("Города вылета и прилёта совпадают.")
                session.destination = iata
                session.step = Step.DATE
        except UnknownCityError as exc:
            options = []
            for label in exc.suggestions:
                code = self._sug_code(label)
                country = place_country(code)
                name = f"{label} · {country}" if country else label
                options.append((name, f"sug:{session.dialog_id}:{code}"))
            return self._prompt(session, error=str(exc), suggestions=options)
        except ParseError as exc:
            return self._prompt(session, error=str(exc))
        return self._prompt(session)

    def on_text(self, chat_id: int | str, text: str) -> list[Reply | SearchRequest]:
        text = text.strip()

        if text.startswith(("/start", "/menu")):
            return [self.start_menu(chat_id)]

        if text == "/tracking":
            return self._my_subscriptions(chat_id)

        if text == "/history":
            return [self._recent_searches(chat_id)]

        if text == "/cancel":
            self.sessions.pop(chat_id, None)
            return [self.start_menu(chat_id)]

        if text == "/help":
            return [self._help_reply()]

        session = self.sessions.get(chat_id)
        quick_allowed = session is None or session.step in {Step.MENU, Step.DONE}
        explicit = text == "/price" or text.startswith("/price ")
        looks_like_route = re.search(r"(?:\d{1,2}[./]\d{1,2}|\d{4}-\d{2}-\d{2})", text)
        if explicit or (quick_allowed and looks_like_route):
            args = text.removeprefix("/price").strip()
            try:
                query = parse_query(args, today=self.today())
            except ParseError as exc:
                return [Reply(text=f"{escape(str(exc))}\nНапример, <i>Самара Ереван 18.12</i>.",
                              keyboard=[[("Найти билеты", "menu:go")]])]
            return [self._search_request(self._load_parameters(chat_id, query, "any", SearchCriteria()))]

        if session is not None:
            if session.step in {Step.ORIGIN, Step.DEST}:
                return [self._set_city(session, text)]
            if session.step in {Step.DATE, Step.RETURN_DATE}:
                try:
                    if session.step == Step.DATE:
                        session.depart = parse_date(text, today=self.today())
                        session.step = Step.TRIP
                    else:
                        assert session.depart
                        session.return_date = parse_return_date(text, session.depart, today=self.today())
                        session.step = Step.BAGGAGE
                except ParseError as exc:
                    return [self._prompt(session, error=str(exc))]
                return [self._baggage_reply(session) if session.step == Step.BAGGAGE else self._prompt(session)]
            if session.step == Step.TRIP:
                return [self._prompt(session, error="Выберите вариант кнопкой.")]
            if session.step == Step.BAGGAGE:
                return [self._baggage_reply(session)]

        if session is not None and session.step == Step.SEARCHING:
            return [Reply(text="⏳ Поиск ещё идёт, подождите завершения.")]

        if session is not None and session.step == Step.THRESHOLD:
            cleaned = re.sub(r"\s+", "", text.removesuffix("₽")).strip()
            if not cleaned.isdecimal() or len(cleaned) > 9:
                return [Reply(text="Введите сумму в рублях, например <code>45000</code>.",
                              keyboard=[[("Отмена", f"cancel:{session.dialog_id}")]])]
            sub_id = session.threshold_sub_id
            value = int(cleaned)
            if self.subs is None or sub_id is None or not self.subs.set_threshold(
                sub_id, int(chat_id), value or None, mode=session.threshold_mode,
            ):
                return [Reply(text="Подписка не найдена",
                              keyboard=[[("Мои отслеживания", "menu:track")]])]
            self.sessions[chat_id] = Session(step=Step.DONE)
            sub = self.subs.get(sub_id)
            answer = "Бюджет сохранён" if value else "Бюджет убран"
            return [self._subscription_reply(sub, answer=answer)] if sub else []

        snap = self.store.get(chat_id)
        if text.removeprefix("-").isdecimal() and len(text) <= 4:
            if snap is None:
                return [self._expired_reply()]
            return [self._ticket_reply(snap, snap.result_id or "", snap.offer_by_number(int(text)), edit=False)]
        if quick_allowed:
            try:
                origin, destination = parse_route(text)
            except ParseError:
                pass
            else:
                session = Session(step=Step.DATE, origin=origin, destination=destination)
                self.sessions[chat_id] = session
                return [self._prompt(session)]
        if session is None or session.step == Step.MENU:
            return [self.start_menu(chat_id)]
        return [Reply(text="Напишите города и дату, например <i>Самара Ереван 18.12</i>.",
                      keyboard=[[("Найти билеты", "menu:go")]])]
