"""Календарь РФ для пятидневки и рекомендованные каникулы по четвертям.

Данные и даты публикаций приведены в docs/forecast-calendar.md. В день
публикации расписание ещё не используем, поскольку время выхода неизвестно.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from typing import NamedTuple

_HOLIDAYS = {*range(101, 109), 223, 308, 501, 509, 612, 1104}
_UNKNOWN = -1


class _Transfers(NamedTuple):
    published: date
    extra_days_off: tuple[int, ...]
    working_saturdays: tuple[int, ...] = ()


# ММДД, включая автоматические переносы при совпадении праздника с выходным.
_TRANSFERS = {
    2024: _Transfers(date(2023, 8, 18), (429, 430, 510, 1230, 1231), (427, 1102, 1228)),
    2025: _Transfers(date(2024, 10, 4), (502, 508, 613, 1103, 1231), (1101,)),
    2026: _Transfers(date(2025, 9, 24), (109, 309, 511, 1231)),
    2027: _Transfers(date(2026, 9, 18), (222, 503, 510, 614, 1105, 1231), (220,)),
}


class _SchoolYear(NamedTuple):
    published: date
    breaks: tuple[tuple[date, date], ...]
    first_grade_extra: tuple[date, date]


_SCHOOL_YEARS = {
    2025: _SchoolYear(date(2025, 8, 20), (
        (date(2025, 10, 25), date(2025, 11, 2)),
        (date(2025, 12, 31), date(2026, 1, 11)),
        (date(2026, 3, 28), date(2026, 4, 5)),
        (date(2026, 5, 27), date(2026, 8, 31)),
    ), (date(2026, 2, 16), date(2026, 2, 22))),
    2026: _SchoolYear(date(2026, 7, 8), (
        (date(2026, 10, 26), date(2026, 11, 3)),
        (date(2026, 12, 31), date(2027, 1, 10)),
        (date(2027, 3, 27), date(2027, 4, 4)),
        (date(2027, 5, 27), date(2027, 8, 31)),
    ), (date(2027, 2, 15), date(2027, 2, 21))),
}


def _day_off(day: date, as_of: date) -> int:
    mmdd = day.month * 100 + day.day
    if mmdd in _HOLIDAYS:
        return 1
    year = _TRANSFERS.get(day.year)
    if year is None or as_of <= year.published:
        return _UNKNOWN
    if mmdd in year.working_saturdays:
        return 0
    return int(day.weekday() >= 5 or mmdd in year.extra_days_off)


def _long_weekend(day: date, as_of: date, off: int) -> int:
    """Принадлежит ли дата блоку как минимум из трёх нерабочих дней подряд."""
    if off != 1:
        return off
    if day.month == 1 and day.day <= 8:
        return 1
    length = 1
    uncertain = False
    for step in (-1, 1):
        for offset in (step, 2 * step):
            neighbor = _day_off(day + timedelta(days=offset), as_of)
            if neighbor != 1:
                uncertain |= neighbor == _UNKNOWN
                break
            length += 1
            if length == 3:
                return 1
    return _UNKNOWN if uncertain else 0


_FIELDS = ("holiday", "day_off", "long_weekend", "school_break", "first_grade_extra")
CALENDAR_FEATURE_NAMES = [
    f"ru_{field}_{role}" for role in ("obs", "depart", "return") for field in _FIELDS
]


@lru_cache(maxsize=8192)
def _features(day: date | None, as_of: date) -> tuple[int, ...]:
    if day is None:
        return (_UNKNOWN,) * len(_FIELDS)
    holiday = int(day.month * 100 + day.day in _HOLIDAYS)
    off = _day_off(day, as_of)
    school = _SCHOOL_YEARS.get(day.year if day.month >= 9 else day.year - 1)
    school_break = first_grade = _UNKNOWN
    if school and as_of > school.published:
        school_break = int(any(start <= day <= end for start, end in school.breaks))
        start, end = school.first_grade_extra
        first_grade = int(start <= day <= end)
    return holiday, off, _long_weekend(day, as_of, off), school_break, first_grade


def calendar_features(as_of: date, depart: date, return_date: date | None) -> tuple[int, ...]:
    """Для всех трёх дат используем только сведения, доступные на момент поиска."""
    return _features(as_of, as_of) + _features(depart, as_of) + _features(return_date, as_of)
