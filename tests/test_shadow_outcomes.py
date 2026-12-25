"""Тесты Shadow Outcome Logger (Фаза 5 мастер-плана)."""
from __future__ import annotations

from avia.shadow_outcomes import ShadowOutcomeLogger


def test_shadow_logger_tracks_accuracy_and_triggers_drift_fallback(tmp_path):
    logger = ShadowOutcomeLogger(tmp_path / "shadow.sqlite")
    # 30 прогнозов с завышенной вероятностью 0.80, но реально скидка случилась только 10 раз (~33%).
    for i in range(30):
        row_id = logger.record(
            origin="MOW",
            destination="AER",
            depart="2027-01-20",
            horizon_days=7,
            model_version="v2_a",
            verdict="wait",
            price_rub=10000,
            score=0.80,
            ts=1000.0 + i,
        )
        dropped = i < 10
        logger.resolve(
            row_id,
            actual_min_rub=9000 if dropped else 10500,
            actual_last_rub=9500 if dropped else 11000,
            resolved_at=2000.0 + i,
        )

    health = logger.health_summary(min_samples=20, max_bias_pp=10.0)
    assert health["resolved"] == 30
    assert health["strong_verdicts"] == 30
    assert health["strong_accuracy"] == round(10 / 30, 4)
    assert health["calibration_bias_pp"] > 40.0
    assert health["should_fallback"] is True
    assert health["reason"] == "calibration_drift"


def test_shadow_logger_buy_verdict_and_empty_state(tmp_path):
    logger = ShadowOutcomeLogger(tmp_path / "shadow.sqlite")
    assert logger.health_summary()["should_fallback"] is False
    row_id = logger.record(
        origin="MOW", destination="LED", depart="2027-01-15",
        horizon_days=7, model_version="v2_b", verdict="buy", price_rub=8000,
    )
    logger.resolve(row_id, actual_min_rub=8200, actual_last_rub=8500)
    health = logger.health_summary(min_samples=1)
    assert health["strong_accuracy"] == 1.0
    assert health["mean_savings_rub"] == 0.0
    assert health["should_fallback"] is False


def test_history_forecast_records_verdict_into_shadow_logger(tmp_path, monkeypatch):
    from datetime import date, datetime, timedelta, timezone

    from avia.config import Settings
    from avia.forecast import PriceForecast
    from avia.history import PriceHistory
    from avia.history_forecast import forecast_line
    from avia.models import Offer, Query, SiteResult

    f_dir = tmp_path / "forecast"
    s = Settings(sites=[], forecast_dir=f_dir)
    h = PriceHistory(tmp_path / "h.sqlite")
    q = Query("MOW", "LED", date.today() + timedelta(days=15))
    now = datetime.now(timezone.utc).timestamp()
    for i in range(10):
        h.annotate(q, [SiteResult("a", True, [Offer("a", 10000 + i, offer_id=f"o{i}")])],
                   now=now - (9 - i) * 3600, search_id=f"s{i}")
    monkeypatch.setattr("avia.forecast.predict_prices", lambda *a, **kw: [PriceForecast(7, 0.78, {})])
    text = forecast_line(h, s, q, (now, 10009), now)
    assert text is not None and "Подождите" in text
    health = ShadowOutcomeLogger(f_dir / "shadow_outcomes.sqlite").health_summary()
    assert health["resolved"] == 0
    import sqlite3
    with sqlite3.connect(f_dir / "shadow_outcomes.sqlite") as db:
        row = db.execute("SELECT verdict, score, price_rub FROM shadow_verdicts").fetchone()
    assert row == ("wait", 0.78, 10009)
