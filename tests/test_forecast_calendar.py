"""Календарные признаки известны ко дню поиска и не зависят от сегодняшней даты."""
from datetime import date, timedelta

import pytest

from avia.forecast_calendar import CALENDAR_FEATURE_NAMES, calendar_features
from avia.forecast_features import FEATURE_NAMES, Observation, extract_features


def calendar(as_of, depart, back=None):
    features = calendar_features(date.fromisoformat(as_of), date.fromisoformat(depart),
                                 date.fromisoformat(back) if back else None)
    return dict(zip(CALENDAR_FEATURE_NAMES, features, strict=True))


@pytest.mark.parametrize("year", [2024, 2025, 2026, 2027])
def test_federal_calendar_annual_totals(year):
    start = date(year, 1, 1)
    days = (date(year + 1, 1, 1) - start).days
    flags = [dict(zip(CALENDAR_FEATURE_NAMES, calendar_features(start, start + timedelta(days=i), None),
                      strict=True)) for i in range(days)]
    assert sum(day["ru_holiday_depart"] for day in flags) == 14
    assert sum(day["ru_day_off_depart"] for day in flags) == 118


@pytest.mark.parametrize("working,off", [
    ("2024-04-27", "2024-04-29"), ("2024-11-02", "2024-04-30"), ("2024-12-28", "2024-12-30"),
    ("2025-11-01", "2025-11-03"), ("2025-02-24", "2025-05-08"), ("2025-03-10", "2025-06-13"),
    ("2026-03-10", "2026-03-09"), ("2026-05-12", "2026-05-11"), ("2027-02-20", "2027-02-22"),
])
def test_transfers_and_automatic_mondays(working, off):
    for day, expected in ((working, 0), (off, 1)):
        flags = calendar(day, day)
        assert flags["ru_holiday_depart"] == 0
        assert flags["ru_day_off_depart"] == flags["ru_day_off_obs"] == expected
        assert flags["ru_long_weekend_depart"] == expected


def test_published_transfers_only_and_no_round_trip():
    before = calendar("2026-09-18", "2027-02-20")
    assert before["ru_day_off_depart"] == before["ru_long_weekend_depart"] == -1
    assert all(v == -1 for k, v in before.items() if k.endswith("_return"))
    after = calendar("2026-09-19", "2027-02-20", "2027-02-22")
    assert after["ru_day_off_depart"] == 0
    assert after["ru_day_off_return"] == after["ru_long_weekend_return"] == 1
    ordinary = calendar("2026-12-25", "2027-01-16")
    assert ordinary["ru_day_off_depart"] == 1 and ordinary["ru_long_weekend_depart"] == 0


def test_unpublished_year_has_fixed_holidays_only():
    flags = calendar("2027-12-01", "2027-12-31", "2028-01-02")
    assert flags["ru_long_weekend_depart"] == 1
    assert flags["ru_holiday_return"] == flags["ru_day_off_return"] == flags["ru_long_weekend_return"] == 1
    flags = calendar("2027-12-01", "2028-01-10", "2028-06-12")
    assert flags["ru_holiday_depart"] == 0 and flags["ru_day_off_depart"] == -1
    assert flags["ru_holiday_return"] == 1 and flags["ru_long_weekend_return"] == -1
    assert flags["ru_school_break_depart"] == flags["ru_school_break_return"] == -1


def test_school_quarters_as_of_publication_and_separate_first_grade_break():
    assert calendar("2026-07-08", "2026-10-26")["ru_school_break_depart"] == -1
    autumn = calendar("2026-07-09", "2026-10-26", "2026-11-03")
    assert autumn["ru_school_break_obs"] == autumn["ru_school_break_depart"] == autumn["ru_school_break_return"] == 1
    spring = calendar("2026-12-25", "2027-04-04", "2027-04-05")
    assert spring["ru_school_break_depart"] == 1 and spring["ru_school_break_return"] == 0
    february = calendar("2026-12-25", "2027-02-16")
    assert february["ru_first_grade_extra_depart"] == 1 and february["ru_school_break_depart"] == 0
    summer = calendar("2027-01-01", "2027-08-31", "2027-09-01")
    assert summer["ru_school_break_depart"] == 1 and summer["ru_school_break_return"] == -1


def test_calendar_features_in_training_and_live_vector():
    row = Observation("MOW", "AER", date(2026, 12, 31), date(2027, 1, 11), 2,
                      date(2026, 11, 4), 5000, 5000, 5000, 1)
    features = dict(zip(FEATURE_NAMES, extract_features(row), strict=True))
    assert features["ru_holiday_obs"] == features["ru_day_off_obs"] == 1
    assert features["ru_long_weekend_obs"] == 0
    assert features["ru_holiday_depart"] == features["is_weekend_depart"] == 0
    assert features["ru_day_off_depart"] == features["ru_school_break_depart"] == 1
    assert features["ru_day_off_return"] == features["ru_school_break_return"] == 0
