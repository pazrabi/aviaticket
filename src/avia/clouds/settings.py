"""Вид сообщений и часовой пояс. Настройка не занимает следующий ввод города или бюджета."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from html import escape

from . import art
from .canvas import cover
from .content import Change, fare, route
from .icons import icon
from .messages import BLUE, GREEN, Page, btn
from .preferences import (
    DELTAS,
    FLAGS,
    PRESETS,
    SKIES,
    ZONES,
    View,
    local_clock,
    zone_name,
)

LABELS = {
    "departure": "Вылет",
    "arrival": "Прилёт",
    "airline": "Компания",
    "baggage": "Багаж",
    "previous": "Было",
    "history": "История цен",
    "cover": "Обложка",
    "caption": "Цена в подписи",
    "icons": "Значки",
}


def settings_page(view: View) -> Page:
    """Единый раздел настроек интерфейса (вид сообщений, небо и будущие опции)."""
    preset_label = next(
        (title for key, title in zip(PRESETS, ("коротко", "обычно", "подробно")) if view.preset(key) == view),
        "свои поля",
    )
    notify_kind = "картинки" if view.cards else "текст"
    board_kind = "картинки" if view.images else "текст"
    design_parts = [
        "обложка вкл." if view.cover else "обложка выкл.",
        "значки вкл." if view.icons else "значки выкл.",
    ]
    if view.caption:
        design_parts.append("цена в подписи")
    now = local_clock(view.zone)
    scene = view.scene(now)
    sky_label = f"{zone_name(view.zone)} · {now:%H:%M} · {SKIES[scene].lower()}" if now else SKIES[scene]
    sky_icon = "moon" if scene == "night" else "sun"
    text = (
        "<b>Настройки</b>\n\n"
        f"• Уведомления: <b>{notify_kind}</b> · {preset_label}\n"
        f"• Табло и билеты: <b>{board_kind}</b>\n"
        f"• Оформление: {' · '.join(design_parts)}\n"
        f"• Небо: <b>{escape(sky_label)}</b>\n\n"
        "Выберите раздел:"
    )
    rows = [
        [
            btn(icon(view, "mail", "Вид сообщений"), "view:open", BLUE),
            btn(icon(view, sky_icon, "Небо"), "sky:open", BLUE),
        ],
        [btn("‹ В меню", "menu:menu")],
    ]
    return Page(text, rows)


def view_page(v: View, tab: str, example: Change | None = None, *, index: int = 0, count: int = 0) -> Page:
    def choice(text: str, action: str, on: bool = False):
        suffix = f":{index}" if count > 1 else ""
        return btn(text, f"view:{v.packed()}:{tab}:{action}{suffix}", BLUE if on else "")

    def toggle(key: str):
        on = getattr(v, key)
        return choice(("✓ " if on else "") + LABELS[key], key, on)

    if tab == "fields":
        rows = [
            [toggle("departure"), toggle("arrival")],
            [toggle("baggage"), toggle("airline")],
            [toggle("previous"), toggle("history")],
            [choice("Разница · " + DELTAS[v.delta], "delta")],
            [choice("‹ Назад", "main")],
        ]
    elif tab == "design":
        rows = [
            [choice("Табло и билеты · " + ("картинки" if v.images else "текст"), "images", v.images)],
            [toggle("cover"), toggle("icons")],
            [toggle("caption")],
            [choice("Сбросить вид", "reset"), choice("‹ Назад", "main")],
        ]
    else:
        presets = [
            choice(title, key, v.preset(key) == v)
            for key, title in zip(PRESETS, ("Коротко", "Обычно", "Подробно"))
        ]
        rows = [
            [choice("Картинка", "cards", v.cards), choice("Текст", "text", not v.cards)],
            presets,
            [choice("Какие поля?", "fields"), choice("Оформление", "design")],
        ]
        if count > 1:
            rows.append([choice("Другой пример", "next")])
    rows.append([btn("Отмена", "view:cancel"), btn(icon(v, "done", "Готово"), f"view:{v.packed()}:{tab}:save", GREEN)])
    label = "<b>Вид уведомлений</b>"
    if example is None:
        selected = [LABELS[k].lower() for k in LABELS if getattr(v, k) and k not in ("cover", "icons", "caption")]
        text = label + "\n" + ("Картинка" if v.cards else "Текст") + " · разница " + DELTAS[v.delta]
        text += "\nМаршрут, дата, цена" + (", " + ", ".join(selected) if selected else "") + "."
        text += "\n\nПосле поиска здесь появится пример с вашим рейсом."
        return Page(text, rows)
    # Реальный пример из своего последнего поиска, без тестовых тарифов или подписки.
    header = "<b>Пример по последнему поиску</b>"
    price = fare(example.current) + " " + example.difference(v.delta)
    text = header + "\n" + escape(route(example.query, True)) + "\n<b>" + escape(price.strip()) + "</b>"
    text += "\n" + escape("\n".join(example.lines(v)))
    caption = header + (
        "\n" + escape(route(example.query, True) + " · " + fare(example.current)) if v.caption else ""
    )
    return Page(text, rows, partial(art.alert, example, v) if v.cards else None, caption)


def adjust(v: View, tab: str, action: str) -> tuple[View, str]:
    if tab not in ("main", "fields", "design"):
        raise ValueError(tab)
    if action in PRESETS:
        return v.preset(action), tab
    if action in ("main", "fields", "design"):
        return v, action
    if action == "reset":
        return View(zone=v.zone), tab
    if action == "delta":
        order = list(DELTAS)
        return replace(v, delta=order[(order.index(v.delta) + 1) % len(order)]), tab
    if action in ("text", "cards"):
        return replace(v, cards=action == "cards"), tab
    if action in FLAGS:
        return replace(v, **{action: not getattr(v, action)}), tab
    raise ValueError(action)


def sky_page(view: View) -> Page:
    now = local_clock(view.zone)
    scene = view.scene(now)
    label = f"{escape(zone_name(view.zone))} · {now:%H:%M} · {SKIES[scene].lower()}" if now else SKIES[scene]
    text = (
        f"<b>{label}</b>\nПриветствие и табло могут меняться по часам вашего города."
        "\n\nНа билете и в уведомлении небо зависит от местного времени вылета."
    )
    if not view.cover:
        text += "\nОбложка скрыта. Включите её в /view."
    rows = [
        [btn(icon(view, "origin", "Изменить город" if now else "По времени моего города"), "sky:page:0", BLUE)],
        [btn(("✓ " if not now else "") + "Всегда закат", "sky:reset")],
        [btn("‹ К настройкам", "settings:open"), btn(icon(view, "done", "Готово"), "menu:menu", GREEN)],
    ]
    return Page(text, rows, partial(cover, scene), text, scene)


def zones_page(view: View, page: int) -> Page:
    size = 5
    total = (len(ZONES) + size - 1) // size
    if not 0 <= page < total:
        raise ValueError(page)
    rows = []
    for index in range(page * size, min(len(ZONES), (page + 1) * size)):
        city, zone = ZONES[index]
        now = local_clock(zone)
        if now:
            rows.append([btn(f"{city} · {now:%H:%M}", f"sky:pick:{index}", BLUE if zone == view.zone else "")])
    rows.extend(
        [
            [
                btn("‹ Ещё", f"sky:page:{(page - 1) % total}"),
                btn(f"{page + 1} из {total}", "sky:noop"),
                btn("Ещё ›", f"sky:page:{(page + 1) % total}"),
            ],
            [btn("‹ Назад", "sky:open")],
        ]
    )
    return Page(
        "<b>Ваше местное время</b>\nВыберите город с таким же временем или напишите "
        "<code>/zone Asia/Tokyo</code>.\n\nГеолокация не нужна. Выбор сохраняется сразу.",
        rows,
    )
