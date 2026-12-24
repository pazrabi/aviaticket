"""Настройки общей поездки. Черновики живут в кнопках и не перехватывают переписку."""

from __future__ import annotations

import re
from dataclasses import replace
from html import escape
from typing import TYPE_CHECKING

from .clouds.messages import GREEN, Rows, btn
from .criteria import ALLOWED_MAX_TRANSFERS, DAY_PARTS, SearchCriteria
from .formatting import money
from .group_cards import GROUP_MODES, trip_title

if TYPE_CHECKING:
    from .group_store import GroupTrip

_BAGS = {"any": "Любой багаж", "with": "С багажом", "without": "Без багажа"}
_TRANSFERS = (None, *ALLOWED_MAX_TRANSFERS)
_HOURS = (None, 8, 15, 24)
_PERIODS = ("Утро 06–12", "День 12–18", "Вечер 18–24", "Ночь 00–06")
_TABS = {
    "b": "Багаж",
    "t": "Пересадки",
    "h": "Время в пути",
    "d": "Вылет",
    "a": "Прилёт",
}


def _mask(parts: frozenset[str]) -> str:
    return format(sum(1 << i for i, part in enumerate(DAY_PARTS) if part in parts), "x")


def _parts(mask: str) -> frozenset[str]:
    bits = int(mask, 16)
    return frozenset(part for i, part in enumerate(DAY_PARTS) if bits & (1 << i))


def _code(bag: str, criteria: SearchCriteria) -> str:
    # По одному символу на багаж, пересадки и длительность, две битовые маски времени,
    # в конце признак сохранения личной оценки часа в пути. При полном сбросе он равен 0.
    hours = _HOURS.index(criteria.max_duration_hours) if criteria.max_duration_hours in _HOURS else "x"
    return (
        f"{tuple(_BAGS).index(bag)}{_TRANSFERS.index(criteria.max_transfers)}{hours}"
        f"{_mask(criteria.depart_parts)}{_mask(criteria.arrive_parts)}{int(criteria.hour_cost is not None)}"
    )


def changed_filters(trip: GroupTrip, value: str) -> tuple[str, SearchCriteria]:
    """Разобрать пару «прежние.новые» и не затереть изменения другого организатора."""
    sub = trip.sub
    old, _, new = value.partition(".")
    if old != _code(sub.baggage_mode, sub.criteria):
        raise ValueError("Условия поездки изменились. Откройте настройки заново.")
    if not re.fullmatch(r"[0-2][0-3][0-3x][0-9a-f]{2}[01]", new):
        raise ValueError("Проверьте выбранные фильтры.")
    return tuple(_BAGS)[int(new[0])], replace(
        sub.criteria,
        max_transfers=_TRANSFERS[int(new[1])],
        max_duration_hours=sub.criteria.max_duration_hours if new[2] == "x" else _HOURS[int(new[2])],
        depart_parts=_parts(new[3]),
        arrive_parts=_parts(new[4]),
        hour_cost=sub.criteria.hour_cost if new[5] == "1" else None,
    )


def _filters(trip: GroupTrip, value: str) -> tuple[str, Rows]:
    sub = trip.sub
    old = _code(sub.baggage_mode, sub.criteria)
    tab, draft = (value[0], value[1:]) if value else ("m", f"{old}.{old}")
    bag, criteria = changed_filters(trip, draft)
    code = _code(bag, criteria)
    prefix = f"grp:filters:{sub.id}:"

    def link(label, page="m", update=code, selected=False):
        return btn(("✓ " if selected else "") + label, f"{prefix}{page}{old}.{update}")

    if tab == "m":
        rows = [
            [link(_TABS["b"], "b"), link(_TABS["t"], "t")],
            [link(_TABS["h"], "h")],
            [link(_TABS["d"], "d"), link(_TABS["a"], "a")],
        ]
        if code != "000000":
            rows.append([link("Сбросить все фильтры", update="000000")])
        conditions = [_BAGS[bag], *criteria.describe()]
        text = "\n".join("• " + escape(item) for item in conditions)
        if sub.flight_filter:
            text += "\nПривязка к рейсу сохранится."
        if code != old:
            text += "\n\nПосле сохранения история цен начнётся заново для новых условий."
            rows.append([btn("Сохранить фильтры", f"grp:change:{sub.id}:{old}.{code}", GREEN)])
        back = "Отмена" if code != old else "‹ К настройкам"
        rows.append([btn(back, f"grp:settings:{sub.id}")])
        return text, rows

    if tab not in _TABS:
        raise ValueError("Такого фильтра нет.")
    text = f"<b>{_TABS[tab]}</b>"
    field = tuple(_TABS).index(tab)

    def option(label, index, selected):
        update = code[:field] + format(index, "x") + code[field + 1 :]
        return link(label, tab if tab in ("d", "a") else "m", update, selected)

    rows = []
    if tab in ("d", "a"):
        text += "\nВремя местное. Можно выбрать несколько вариантов."
        if sub.return_date:
            text += " Фильтр действует на перелёт туда."
        mask = int(code[field], 16)
        for i, label in enumerate(_PERIODS):
            bit = 1 << i
            rows.append([option(label, mask ^ bit, mask & bit)])
        rows.append([option("Любое время", 0, not mask)])
    else:
        labels = {
            "b": tuple(_BAGS.values()),
            "t": ("Любые", "Только прямые", "До 1 пересадки", "До 2 пересадок"),
            "h": ("Без ограничения", "До 8 ч", "До 15 ч", "До 24 ч"),
        }[tab]
        rows = [[option(label, i, code[field] == str(i))] for i, label in enumerate(labels)]
    rows.append([link("‹ К фильтрам")])
    return text, rows


def _budget(trip: GroupTrip, value: str) -> tuple[str, Rows]:
    if value and not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise ValueError("Укажите сумму от 1 до 999 999 999 ₽.")
    sub = trip.sub

    def digit(label, digits):
        return btn(label, f"grp:budget:{sub.id}" + (f":{digits}" if digits else ""))

    text = "Бюджет на всех пассажиров"
    if sub.threshold:
        text += f" · сейчас {money(sub.threshold, 'RUB')}"
    text += "\n" + (f"<b>{money(int(value), 'RUB')}</b>" if value else "Введите сумму в рублях кнопками.")
    rows = []
    if len(value) < 9:
        rows.extend([digit(d, value + d) for d in line] for line in ("123", "456", "789"))
    if value:
        edits = [digit("⌫", value[:-1])]
        if len(value) < 9:
            edits.insert(0, digit("0", value + "0"))
        if len(value) > 1:
            edits.insert(0, digit("Стереть всё", ""))
        rows.append(edits)
        rows.append([btn("Сохранить бюджет", f"grp:limit:{sub.id}:{value}", GREEN)])
    if sub.threshold:
        if sub.notification_mode == "budget":
            text += "\nЕсли убрать бюджет, останутся уведомления о снижении от 3%."
        rows.append([btn("Убрать бюджет", f"grp:limit:{sub.id}:0")])
    rows.append([btn("Отмена", f"grp:settings:{sub.id}")])
    return text, rows


def settings_page(
    trip: GroupTrip, action: str = "settings", value: str = "", *, min_pct: int | None = None
) -> tuple[str, dict]:
    """Все действия в беседе обрабатываются только после проверки прав организатора."""
    sub = trip.sub
    q = sub.query()
    title = f"{trip_title(q)} · {q.adults} пасс."
    if sub.flight_filter:
        title += " · " + escape(sub.flight_filter[:5])
    if action == "filters":
        text, rows = _filters(trip, value)
    elif action == "budget":
        text, rows = _budget(trip, value)
    elif action == "stop" and not value:
        text = "Остановить отслеживание для всей беседы? Бот перестанет проверять цену."
        rows = [
            [btn("Да, остановить", f"grp:confirmstop:{sub.id}", "danger")],
            [btn("Отмена", f"grp:settings:{sub.id}")],
        ]
    elif action == "settings" and not value:
        text = "<b>Когда писать в беседу?</b>\n"
        if sub.threshold:
            text += f"Бюджет на всех — {money(sub.threshold, 'RUB')}. "
            text += (
                "При отслеживании снижения или роста также сообщу, когда цена опустится до бюджета или ниже."
            )
        else:
            text += "Можно задать бюджет на всех, чтобы я сообщил, когда цена уложится в него."
        text += "\nБез уведомлений продолжу обновлять карточку."
        rows = []
        for mode, label in GROUP_MODES.items():
            if mode == "budget" and not sub.threshold:
                continue
            mark = "✓ " if mode == sub.notification_mode else ""
            rows.append([btn(mark + label, f"grp:mode:{sub.id}:{mode}")])
        budget = "Изменить бюджет" if sub.threshold else "Задать бюджет"
        if min_pct is not None:
            rows.append([
                btn(("✓ " if min_pct == p else "") + f"от {p}%", f"grp:pct:{sub.id}:{p}")
                for p in (3, 5, 10)
            ])
        rows.extend(
            [
                [
                    btn(budget, f"grp:budget:{sub.id}"),
                    btn("Фильтры", f"grp:filters:{sub.id}"),
                ],
                [btn("Остановить отслеживание", f"grp:stop:{sub.id}")],
                [btn("Закрыть", f"grp:close:{sub.id}")],
            ]
        )
    else:
        raise ValueError("Откройте настройки заново.")
    return title + "\n\n" + text, {"inline_keyboard": rows}
