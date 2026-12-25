"""Shadow Outcome Logger (Фаза 5): журнал живых советов и авто-контроль деградации."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_verdicts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL NOT NULL,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    depart          TEXT NOT NULL,
    return_date     TEXT NOT NULL DEFAULT '',
    adults          INTEGER NOT NULL DEFAULT 1,
    horizon_days    INTEGER NOT NULL,
    model_version   TEXT NOT NULL,
    verdict         TEXT NOT NULL,
    score           REAL,
    price_rub       INTEGER NOT NULL,
    resolved_at     REAL,
    actual_min_rub  INTEGER,
    actual_last_rub INTEGER,
    actual_drop     INTEGER
);
CREATE INDEX IF NOT EXISTS ix_shadow_verdicts_unresolved
    ON shadow_verdicts (resolved_at, ts);
"""


class ShadowOutcomeLogger:
    """Фиксирует показанные вердикты и сводит фактические исходы через horizon_days."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.executescript(SCHEMA)
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def record(
        self,
        *,
        origin: str,
        destination: str,
        depart: str,
        horizon_days: int,
        model_version: str,
        verdict: str,
        price_rub: int,
        score: float | None = None,
        return_date: str = "",
        adults: int = 1,
        ts: float | None = None,
    ) -> int:
        now = time.time() if ts is None else float(ts)
        with closing(self._connect()) as db:
            cur = db.execute(
                """INSERT INTO shadow_verdicts
                     (ts, origin, destination, depart, return_date, adults, horizon_days,
                      model_version, verdict, score, price_rub)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now, origin.upper(), destination.upper(), depart, return_date, adults,
                 int(horizon_days), model_version, verdict, score, int(price_rub)),
            )
            db.commit()
            return int(cur.lastrowid)

    def resolve(
        self,
        row_id: int,
        *,
        actual_min_rub: int,
        actual_last_rub: int,
        drop_threshold: float = 0.05,
        resolved_at: float | None = None,
    ) -> None:
        now = time.time() if resolved_at is None else float(resolved_at)
        with closing(self._connect()) as db:
            row = db.execute("SELECT price_rub FROM shadow_verdicts WHERE id = ?", (row_id,)).fetchone()
            if row is None or row[0] <= 0:
                return
            dropped = int((row[0] - actual_min_rub) / row[0] >= drop_threshold)
            db.execute(
                """UPDATE shadow_verdicts
                   SET resolved_at = ?, actual_min_rub = ?, actual_last_rub = ?, actual_drop = ?
                   WHERE id = ?""",
                (now, int(actual_min_rub), int(actual_last_rub), dropped, row_id),
            )
            db.commit()

    def health_summary(
        self,
        *,
        since_ts: float | None = None,
        min_samples: int = 30,
        max_bias_pp: float = 10.0,
    ) -> dict[str, Any]:
        """Считает точность сильных вердиктов и флаг авто-отката при дрейфе калибровки."""
        params: list[Any] = []
        where = "WHERE resolved_at IS NOT NULL"
        if since_ts is not None:
            where += " AND ts >= ?"
            params.append(float(since_ts))
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT verdict, score, price_rub, actual_min_rub, actual_last_rub, actual_drop, adults "
                f"FROM shadow_verdicts {where}",
                params,
            ).fetchall()
        if not rows:
            return {"resolved": 0, "should_fallback": False, "reason": "no_resolved_data"}

        hits = 0
        strong = 0
        savings = []
        probs = []
        drops = []
        for verdict, score, price, act_min, act_last, act_drop, adults in rows:
            pax = max(1, adults)
            if verdict in ("buy", "wait"):
                strong += 1
                if (verdict == "wait" and act_drop == 1) or (verdict == "buy" and act_drop == 0):
                    hits += 1
                chosen = act_min if (verdict == "wait" and act_drop == 1) else (act_last if verdict == "wait" else price)
                savings.append((price - chosen) / pax)
            if score is not None and 0.0 <= score <= 1.0:
                probs.append(float(score))
                drops.append(int(act_drop))

        bias_pp = (
            round(100.0 * (sum(probs) / len(probs) - sum(drops) / len(drops)), 2)
            if probs else None
        )
        acc = round(hits / strong, 4) if strong > 0 else None
        drift = bias_pp is not None and abs(bias_pp) > max_bias_pp and len(probs) >= min_samples
        return {
            "resolved": len(rows),
            "strong_verdicts": strong,
            "strong_accuracy": acc,
            "mean_savings_rub": round(sum(savings) / len(savings), 1) if savings else None,
            "calibration_bias_pp": bias_pp,
            "should_fallback": bool(drift),
            "reason": "calibration_drift" if drift else "ok",
        }
