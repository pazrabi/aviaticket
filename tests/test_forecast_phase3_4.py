"""Тесты Фаз 3–4 мастер-плана: бюджет сборщика, соседи Aviasales, 3-статусный вердикт и Cold-Start."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from avia import advice, tp_recent
from avia.config import HIGH_TURNOVER_BG_HORIZONS_DAYS, Settings
from avia.history_forecast import action_verdict
from avia.models import Query


def test_bg_collector_default_interval_can_fill_daily_budget():
    s = Settings(sites=[])
    max_runs_by_interval = 1440 // s.bg_collect_interval_minutes
    assert max_runs_by_interval >= s.bg_collect_max_per_day
    assert HIGH_TURNOVER_BG_HORIZONS_DAYS == (7, 14, 28, 45)


def test_tp_recent_parse_neighbors_extracts_free_adjacent_dates():
    received = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    found = (received - timedelta(hours=2)).isoformat()
    q = Query("MOW", "AER", date(2027, 1, 10))
    payload = {
        "success": True,
        "currency": "RUB",
        "data": [
            {"origin": "MOW", "destination": "AER", "depart_date": "2027-01-10", "value": 9000,
             "trip_class": 0, "actual": True, "show_to_affiliates": True, "found_at": found},
            {"origin": "MOW", "destination": "AER", "depart_date": "2027-01-09", "value": 10000,
             "trip_class": 0, "actual": True, "show_to_affiliates": True, "found_at": found},
            {"origin": "MOW", "destination": "AER", "depart_date": "2027-01-12", "value": 12000,
             "trip_class": 0, "actual": True, "show_to_affiliates": True, "found_at": found},
            {"origin": "MOW", "destination": "AER", "depart_date": "2027-01-20", "value": 7000,
             "trip_class": 0, "actual": True, "show_to_affiliates": True, "found_at": found},
        ],
    }
    neighbors = tp_recent.parse_neighbors(payload, q, received, max_delta_days=3)
    assert [n.query.depart.isoformat() for n in neighbors] == ["2027-01-09", "2027-01-12"]
    assert tp_recent.neighbor_price_ratio(9000, neighbors) == pytest.approx(9000 / 11000)


def test_action_verdict_maps_probabilities_to_three_states():
    assert action_verdict(0.20) == ("buy", "🟢 Берите сейчас")
    assert action_verdict(0.50) == ("hold", "🟡 Цена обычная · Мониторьте")
    assert action_verdict(0.78) == ("wait", "🔵 Подождите · Включить отслеживание")


def test_cold_start_advice_covers_zero_history_searches():
    # Ниже типичной по направлению -> buy.
    low = advice.cold_start_advice(8000, direction_median=10000, days_to_departure=20)
    assert low is not None and low.verdict == "buy"

    # Выше типичной и далеко до вылета -> wait.
    high = advice.cold_start_advice(12000, direction_median=10000, days_to_departure=30)
    assert high is not None and high.verdict == "wait"

    # Дефицит (второй билет дороже на 20%) при обычной цене -> buy.
    scarce = advice.cold_start_advice(10000, direction_median=10000, days_to_departure=20, second_gap_pct=20.0)
    assert scarce is not None and scarce.verdict == "buy" and scarce.confidence == "средняя"

    # Дешевле соседних дат -> buy.
    cheap_neighbor = advice.cold_start_advice(10000, direction_median=None, days_to_departure=20, neighbor_ratio=0.85)
    assert cheap_neighbor is not None and cheap_neighbor.verdict == "buy"

    # Полное отсутствие ориентиров -> полезный neutral с предложением трекинга.
    empty = advice.cold_start_advice(10000, direction_median=None, days_to_departure=20)
    assert empty is not None and empty.verdict == "neutral" and "отслеживание" in empty.text


@pytest.mark.asyncio
async def test_bot_history_shows_cold_start_advice_below_ten_observations(tmp_path):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from avia.bot import Bot
    from avia.config import Settings
    from avia.dialog import HistoryRequest
    from avia.history import PriceHistory
    from avia.models import Offer, SiteResult

    bot = SimpleNamespace(
        s=Settings(sites=[], storage_dir=tmp_path, cloud_cards=False),
        history=PriceHistory(tmp_path / "h.sqlite"),
        subs=None,
        send=AsyncMock(),
        send_photo=AsyncMock(),
        cloud=SimpleNamespace(prefs=AsyncMock(return_value=SimpleNamespace(images=True))),
    )
    q = Query("MOW", "LED", date.today() + timedelta(days=20))
    now = time.time()
    for i, price in enumerate((10000, 10000, 8000)):
        bot.history.annotate(
            q, [SiteResult("site", True, [Offer("site", price, offer_id=f"o{i}")])],
            now=now - (2 - i) * 3600, search_id=f"s{i}",
        )
    await Bot._handle_history_request(bot, 1, HistoryRequest(q))
    text = bot.send.await_args.args[1]
    assert "Совет:" in text and "ниже типичной" in text


def test_collector_kpi_counts_unique_flight_days_per_100_attempts(tmp_path):
    from avia.bg_collector import collector_kpi
    from avia.history import PriceHistory
    from avia.models import Offer, SiteResult

    history = PriceHistory(tmp_path / "h.sqlite")
    today = date(2026, 12, 25)
    with history._connect() as db:
        db.execute("INSERT INTO bg_collect_daily (day, attempts) VALUES (?, ?)", (today.isoformat(), 50))
    q = Query("MOW", "LED", today + timedelta(days=10))
    now = datetime(2026, 12, 25, 10, tzinfo=timezone.utc).timestamp()
    for i in range(5):
        history.annotate(q, [SiteResult("a", True, [Offer("a", 5000 + i, offer_id=f"o{i}")])], now=now + i, search_id=f"s{i}")
    kpi = collector_kpi(history, days=7, today=today)
    assert kpi["attempts"] == 50
    assert kpi["flight_days"] == 1
    assert kpi["flight_days_per_100_attempts"] == 2.0

