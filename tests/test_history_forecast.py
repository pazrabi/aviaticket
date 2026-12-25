"""Показ прогноза в истории маршрута без отправок в Telegram."""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from avia.bot import Bot
from avia.config import Settings
from avia.criteria import SearchCriteria
from avia.dialog import HistoryRequest
from avia.history import PriceHistory
from avia.history_forecast import forecast_line
from avia.models import Offer, Query, SiteResult

pytestmark = pytest.mark.asyncio


@pytest.fixture
def bot(tmp_path):
    settings = Settings(sites=[], storage_dir=tmp_path, cloud_cards=False)
    return SimpleNamespace(
        s=settings, history=PriceHistory(tmp_path / "history.sqlite"), subs=None,
        send=AsyncMock(), send_photo=AsyncMock(),
        cloud=SimpleNamespace(prefs=AsyncMock(return_value=SimpleNamespace(images=True))),
    )


def fill(bot, *, age=0, days=8, count=10, mixed=False, **kwargs):
    q = Query("MOW", "LED", date.today() + timedelta(days=days), **kwargs)
    now = time.time() - age
    for i in range(count):
        offer = Offer("site", 10_000 + i, currency="USD" if mixed and not i else q.currency, offer_id=str(i))
        bot.history.annotate(
            q, [SiteResult("site", True, [offer])], now=now - (count - 1 - i) * 7200, search_id=f"s{i}"
        )
    return q


@pytest.mark.parametrize("photo,tp,prob,expected", [
    (False, True, 0.72, "72%"), (True, False, 0.9998, "более 99%"), (True, True, 0.001, "менее 1%"),
])
async def test_history_uses_matching_price_in_worker_thread(bot, monkeypatch, photo, tp, prob, expected):
    bot.s.cloud_cards = photo
    bot.s.forecast_tp = tp
    q = fill(bot, return_date=date.today() + timedelta(days=10))
    monkeypatch.setattr("avia.charts.render_price_chart", lambda *a, **kw: b"chart")
    ui_thread = threading.get_ident()

    def predict(history, query, *, stats, forecast_dir, now, use_tp, shadow):
        assert shadow is False
        assert threading.get_ident() != ui_thread
        assert history is bot.history and query == q
        assert stats["last_price"] == 10_009 and stats["samples"] == 10
        assert forecast_dir == bot.s.forecast_dir and use_tp is tp
        assert now <= time.time()
        return prob

    monkeypatch.setattr("avia.forecast.predict_drop_prob", predict)
    await Bot._handle_history_request(bot, 1, HistoryRequest(q))
    if photo:
        bot.send.assert_not_awaited()
        text = bot.send_photo.await_args.kwargs["caption"]
        assert len(text) <= 1024
    else:
        bot.send_photo.assert_not_awaited()
        text = bot.send.await_args.args[1]
    assert "Прогноз модели" in text and "5% или больше" in text and "за следующие 7 дней" in text
    assert "до вылета" not in text
    assert expected in text and "последним замером" in text and "Совет" not in text


@pytest.mark.parametrize("scenario", [
    "off", "compacted", "stale", "mixed", "group", "dollars", "today", "tomorrow", "subscription", "price_changed",
])
async def test_history_suppresses_forecast_for_unmatched_data(bot, monkeypatch, scenario):
    options = {
        "group": {"adults": 2}, "dollars": {"currency": "USD"}, "today": {"days": 0},
        "tomorrow": {"days": 1}, "stale": {"age": 86400}, "mixed": {"mixed": True},
    }
    q = fill(bot, **options.get(scenario, {}))
    req = HistoryRequest(q)
    if scenario == "off":
        bot.s.forecast_enabled = False
    elif scenario == "compacted":
        series = bot.history.route_series(q)
        with bot.history._connect() as db:
            db.execute("DELETE FROM price_history WHERE search_id='s0'")
        monkeypatch.setattr(bot.history, "route_series", lambda q: series)
    elif scenario == "subscription":
        sub = SimpleNamespace(id=4, chat_id=1, criteria=SearchCriteria(), flight_filter=None, baggage_mode="with")
        bot.subs = SimpleNamespace(get=lambda sid: sub, price_series=lambda *args: bot.history.route_series(q))
        req = HistoryRequest(q, subscription_id=sub.id)
    elif scenario == "price_changed":
        monkeypatch.setattr(bot.history, "route_stats", lambda *a, **kw: {"last_price": 1234})
    predictor = Mock(return_value=0.5)
    monkeypatch.setattr("avia.forecast.predict_drop_prob", predictor)
    await Bot._handle_history_request(bot, 1, req)
    predictor.assert_not_called()
    text = bot.send.await_args.args[1]
    assert "Совет" in text and "Прогноз модели" not in text


@pytest.mark.parametrize("outcome", [None, float("nan"), -0.5, 5.0, RuntimeError("no model")])
async def test_history_preserves_rules_on_forecast_failure(bot, monkeypatch, outcome):
    q = fill(bot)
    predictor = Mock(side_effect=[outcome])
    monkeypatch.setattr("avia.forecast.predict_drop_prob", predictor)
    await Bot._handle_history_request(bot, 1, HistoryRequest(q))
    predictor.assert_called_once()
    text = bot.send.await_args.args[1]
    assert "Совет" in text and "Прогноз модели" not in text


async def test_history_keeps_forecast_if_chart_caption_would_overflow(bot, monkeypatch):
    bot.s.cloud_cards = True
    q = fill(bot)
    monkeypatch.setattr("avia.charts.render_price_chart", lambda *a, **kw: b"chart")
    monkeypatch.setattr("avia.bot.city_name", lambda code: "X" * 410)
    monkeypatch.setattr("avia.forecast.predict_drop_prob", lambda *a, **kw: 0.3)
    await Bot._handle_history_request(bot, 1, HistoryRequest(q))
    bot.send_photo.assert_not_awaited()
    text = bot.send.await_args.args[1]
    assert len(text) > 1024 and "Прогноз модели" in text and "30%" in text


async def test_history_clips_forecast_to_day_before_departure(bot, monkeypatch):
    q = fill(bot, days=4)
    monkeypatch.setattr("avia.forecast.predict_drop_prob", lambda *a, **kw: 0.3)
    await Bot._handle_history_request(bot, 1, HistoryRequest(q))
    text = bot.send.await_args.args[1]
    assert "за следующие 3 дня" in text
    assert f"по {q.depart - timedelta(days=1):%d.%m} включительно" in text


async def test_history_rejects_last_check_across_midnight(bot, monkeypatch):
    now = datetime.combine(date.today(), datetime.min.time()).timestamp() + 300
    monkeypatch.setattr(time, "time", lambda: now)
    q = fill(bot, age=600)
    predictor = Mock(return_value=0.3)
    monkeypatch.setattr("avia.forecast.predict_drop_prob", predictor)
    assert forecast_line(bot.history, bot.s, q, (now - 600, 10_009), now) is None
    predictor.assert_not_called()
