"""Дата выдачи со страницы (OFFER_DATE_FROM_PAGE) для парсеров, которые подписывали билет датой запроса.

Сайт пишет день и месяц без года («1 декабря»); год — ближайший к дате запроса, по правилу City Travel.
"""
from __future__ import annotations

from datetime import date

from .city_travel import _parse_date


def ru_day_month(day: str, month: str, near: date | None) -> date | None:
    """«1» и «декабря» → дата, год ближайший к near; непонятный месяц, нет near или 31 февраля — None."""
    return _parse_date(f"{day} {month}", near)
