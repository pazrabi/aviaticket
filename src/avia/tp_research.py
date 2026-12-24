"""Отдельная выборка для проверки признаков модели. Не изменяет цены бота или саму модель."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

from . import tp_recent
from .models import Query

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tp_observations (
    origin TEXT NOT NULL, destination TEXT NOT NULL,
    depart TEXT NOT NULL, back TEXT NOT NULL,
    price_rub INTEGER NOT NULL CHECK(price_rub > 0),
    found_at REAL NOT NULL, received_at REAL NOT NULL, valid_until REAL NOT NULL,
    CHECK(found_at <= received_at AND received_at < valid_until),
    PRIMARY KEY (origin, destination, depart, back, found_at, price_rub)
) WITHOUT ROWID
"""


def _key(q: Query) -> tuple[str, str, str, str]:
    # В этой выборке фиксированы рынок RU, экономкласс, один взрослый и рубли.
    if not tp_recent.supported(q):
        raise ValueError("Запрос не подходит для сравнения")
    return q.origin, q.destination, q.depart.isoformat(), q.return_date.isoformat() if q.return_date else ""


class ObservationArchive:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory.resolve() / "aviasales_observations.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(_SCHEMA)

    def record(self, items: list[tp_recent.Observation]) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            for item in items:
                if not item.usable_at(item.received_at, tp_recent.FEATURE_AGE):
                    continue
                # Повтор того же наблюдения не переносит его в новый момент времени.
                db.execute("""
                    INSERT INTO tp_observations VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT DO UPDATE SET
                        received_at=excluded.received_at, valid_until=excluded.valid_until
                    WHERE excluded.received_at < tp_observations.received_at
                """, (*_key(item.query), item.price, item.found_at.timestamp(), item.received_at.timestamp(),
                      item.deadline(tp_recent.FEATURE_AGE).timestamp()))

    def features_at(self, q: Query, as_of: datetime) -> dict[str, int | float] | None:
        """На момент прогноза должны быть известны и цена, и сам факт наблюдения."""
        if as_of.utcoffset() is None:
            raise ValueError("Момент прогноза должен содержать часовой пояс")
        t = as_of.timestamp()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("""
                SELECT price_rub, found_at FROM tp_observations
                WHERE origin=? AND destination=? AND depart=? AND back=?
                  AND found_at>? AND found_at<=? AND received_at<=? AND valid_until>?
                ORDER BY found_at DESC, price_rub ASC
            """, (*_key(q), t - tp_recent.FEATURE_AGE.total_seconds(), t, t, t)).fetchall()
        if not rows:
            return None
        return {"tp_last_rub": rows[0][0], "tp_min_rub": min(r[0] for r in rows),
                "tp_age_seconds": t - rows[0][1], "tp_samples": len(rows)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Сохранить один ответ API для исследования цен")
    parser.add_argument("origin")
    parser.add_argument("destination")
    parser.add_argument("depart", type=date.fromisoformat)
    parser.add_argument("--return-date", type=date.fromisoformat)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    token = os.getenv("TP_TOKEN", "").strip()
    q = Query(args.origin.upper(), args.destination.upper(), args.depart, return_date=args.return_date)
    if not token or not tp_recent.supported(q):
        parser.error("Нужны TP_TOKEN в окружении и корректный маршрут")
    try:
        items = asyncio.run(tp_recent.fetch(q, token))
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        parser.error(f"Запрос не выполнен ({type(exc).__name__})")
    archive = ObservationArchive(args.directory.resolve())
    archive.record(items)
    print(json.dumps({"eligible": len(items), "features": archive.features_at(q, datetime.now(timezone.utc))}))


if __name__ == "__main__":
    main()
