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
