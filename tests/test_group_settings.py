"""Пройдем меню совместной поездки только по кнопкам, которые получит Telegram."""

from dataclasses import replace
from datetime import date

import pytest

from avia.criteria import SearchCriteria
from avia.group_settings import changed_filters, settings_page
from avia.group_store import GroupTrip
from avia.subscriptions import Subscription


@pytest.fixture
def trip():
    sub = Subscription(
        id=2**63 - 1,
        chat_id=-10,
        origin="KUF",
        destination="EVN",
        depart=date(2027, 12, 24),
        return_date=date(2028, 1, 2),
        adults=4,
        baggage_mode="with",
        criteria=SearchCriteria(1, 8, {"day"}, {"night"}, 500),
        notification_mode="drop",
        flight_filter="07:35|11:20|0|SU123",
    )
    return GroupTrip(sub, 42, 0, 1, {}, None, None, False, None)


def buttons(trip, page):
    result = {}
    for row in page[1]["inline_keyboard"]:
        assert row
        for button in row:
            key = button["callback_data"]
            assert 0 < len(key.encode()) <= 64
            prefix, action, sid, *args = key.split(":")
            assert prefix == "grp" and int(sid) == trip.sub.id and len(args) <= 1
            result[button["text"]] = (action, args[0] if args else "")
    return result


def click(trip, page, label):
    return settings_page(trip, *buttons(trip, page)[label])


def test_modes_and_stop_confirmation(trip):
    main = settings_page(trip)
    assert "2027" in main[0] and "2028" in main[0] and "07:35" in main[0]
    assert buttons(trip, main)["✓ Снижение от 3%"] == ("mode", "drop")
    assert ("mode", "budget") not in buttons(trip, main).values()
    trip.sub.threshold = 41000
    main = settings_page(trip)
    options = buttons(trip, main)
    assert {v for a, v in options.values() if a == "mode"} == {
        "drop",
        "changes",
        "budget",
        "silent",
    }
    assert ("confirmstop", "") not in options.values()
    confirm = click(trip, main, "Остановить отслеживание")
    assert buttons(trip, confirm)["Да, остановить"] == ("confirmstop", "")
    assert click(trip, confirm, "Отмена") == main
    assert options["Закрыть"] == ("close", "")


def test_budget_calculator_uses_only_valid_digits_and_requires_save(trip):
    main = settings_page(trip)
    keyboard = click(trip, main, "Задать бюджет")
    assert "0" not in buttons(trip, keyboard)
    for digit in "45010":
        keyboard = click(trip, keyboard, digit)
    keyboard = click(trip, click(trip, keyboard, "⌫"), "0")
    assert buttons(trip, keyboard)["Сохранить бюджет"] == ("limit", "45010")
    assert "45 010 ₽" in keyboard[0].replace("\xa0", " ")
    assert click(trip, keyboard, "Отмена") == main
    for digit in "0000":
        keyboard = click(trip, keyboard, digit)
    assert not any(b.isdigit() for b in buttons(trip, keyboard))
    assert click(trip, keyboard, "Стереть всё") == click(trip, main, "Задать бюджет")
    assert trip.sub.threshold is None
    trip.sub.threshold = 75000
    trip.sub.notification_mode = "budget"
    keyboard = settings_page(trip, "budget")
    assert buttons(trip, keyboard)["Убрать бюджет"] == ("limit", "0")
    assert "снижении от 3%" in keyboard[0]


def test_multiple_edits_remain_a_draft_until_confirmed(trip):
    initial = trip.sub.criteria
    main = settings_page(trip)
    page = click(trip, main, "Фильтры")
    assert "Сохранить фильтры" not in buttons(trip, page)
    page = click(trip, click(trip, page, "Багаж"), "Без багажа")
    page = click(trip, click(trip, page, "Пересадки"), "Только прямые")
    page = click(trip, click(trip, page, "Время в пути"), "До 15 ч")
    page = click(trip, click(trip, page, "Вылет"), "Утро 06–12")
    assert "✓ День 12–18" in buttons(trip, page)
    page = click(trip, page, "‹ К фильтрам")
    page = click(trip, click(trip, page, "Прилёт"), "Любое время")
    page = click(trip, page, "‹ К фильтрам")
    assert "история цен начнётся заново" in page[0] and "Привязка к рейсу" in page[0]
    assert click(trip, page, "Отмена") == main
    assert trip.sub.baggage_mode == "with" and trip.sub.criteria == initial
    action, value = buttons(trip, page)["Сохранить фильтры"]
    assert action == "change"
    assert changed_filters(trip, value) == (
        "without",
        SearchCriteria(0, 15, {"morning", "day"}, set(), 500),
    )
    trip.sub.criteria = replace(initial, max_transfers=0)
    with pytest.raises(ValueError, match="изменились"):
        changed_filters(trip, value)


def test_reset_includes_baggage_and_preserves_original_until_applied(trip):
    page = click(trip, settings_page(trip, "filters"), "Сбросить все фильтры")
    _, value = buttons(trip, page)["Сохранить фильтры"]
    assert changed_filters(trip, value) == ("any", SearchCriteria())
    assert trip.sub.baggage_mode == "with"
    with pytest.raises(ValueError, match="фильтры"):
        changed_filters(trip, value[:-1] + "z")


@pytest.mark.parametrize("value", ["-1", "0", "01234", "1000000000", "1.5", "1\n", "²", "٣"])
def test_invalid_budget_values(trip, value):
    with pytest.raises(ValueError, match="сумму"):
        settings_page(trip, "budget", value)
