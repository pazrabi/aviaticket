"""Фоновый сбор цен по популярным маршрутам для накопления обучающей выборки."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from .config import Settings
from .history import PriceHistory, matches_forecast_trip, parse_seed_routes
from .models import Query
from .offers import assign_ids

log = logging.getLogger("avia.bg_collector")


def collector_kpi(history: PriceHistory, *, days: int = 7, today: date | None = None) -> dict[str, float | int]:
    """KPI эффективности фонового сбора: уникальных вылет-дней на 100 попыток."""
    end_day = today or date.today()
    start_day = end_day - timedelta(days=max(1, days) - 1)
    attempts = 0
    flight_days = 0
    with history._connect() as db:
        row = db.execute(
            "SELECT COALESCE(SUM(attempts), 0) FROM bg_collect_daily WHERE day >= ? AND day <= ?",
            (start_day.isoformat(), end_day.isoformat()),
        ).fetchone()
        attempts = int(row[0]) if row else 0
        row_fd = db.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT DISTINCT origin, destination, depart, return_date, adults, day "
            "  FROM forecast_searches WHERE day >= ? AND day <= ? AND currency = 'RUB'"
            ")",
            (start_day.isoformat(), end_day.isoformat()),
        ).fetchone()
        flight_days = int(row_fd[0]) if row_fd else 0
    per_100 = round(100.0 * flight_days / attempts, 2) if attempts > 0 else 0.0
    return {
        "days": max(1, days),
        "attempts": attempts,
        "flight_days": flight_days,
        "flight_days_per_100_attempts": per_100,
    }


class BackgroundCollector:
    """Фоновый сбор цен по популярным маршрутам в часы простоя."""

    def __init__(
        self,
        history: PriceHistory,
        search_fn: Callable[[Query], Any],
        is_idle: Callable[[], bool],
        settings: Settings,
        clock: Callable[[], float] = time.time,
        today: Callable[[], date] = date.today,
    ) -> None:
        self.history = history
        self.search_fn = search_fn
        self.is_idle = is_idle
        self.s = settings
        self.settings = settings
        self._clock = clock
        self._today = today
        self._cur_date: date = self._today()
        self._done_today: int = 0
        self._selection_lock = asyncio.Lock()
        self._slots: dict[tuple[str, str, int], date] = {}
        if isinstance(self.history, PriceHistory):
            try:
                self._done_today = self.history.bg_attempts(self._cur_date)
                self._sync_slots()
            except Exception:
                log.exception("ошибка первичной синхронизации слотов")

    def _check_date(self) -> None:
        cur = self._today()
        if cur != self._cur_date:
            self._cur_date = cur
            self._done_today = 0

    @property
    def done_today(self) -> int:
        self._check_date()
        return self._done_today

    def _get_routes(self) -> list[tuple[str, str]]:
        if hasattr(self.history, "get_bg_routes"):
            try:
                return self.history.get_bg_routes(
                    top_routes=self.s.bg_collect_top_routes,
                    seed_routes=self.s.bg_collect_seed_routes,
                    now=self._clock(),
                )
            except Exception:
                log.exception("ошибка получения популярных маршрутов")
        return parse_seed_routes(self.s.bg_collect_seed_routes)

    def _sync_slots(self) -> list[tuple[str, str, date]]:
        """Обновляет и возвращает активные пары (route, depart_date)."""
        if hasattr(self.history, "sync_bg_slots"):
            try:
                return self.history.sync_bg_slots(
                    today=self._today(),
                    top_routes=self.s.bg_collect_top_routes,
                    seed_routes=self.s.bg_collect_seed_routes,
                    horizons_days=self.s.bg_collect_horizons_days,
                    slots=self._slots,
                    now=self._clock(),
                )
            except Exception:
                log.exception("ошибка синхронизации слотов")
        return []

    @property
    def distinct_routes_count(self) -> int:
        return len(self._get_routes())

    @property
    def active_pairs_count(self) -> int:
        return len(self._sync_slots())

    @property
    def active_pairs(self) -> list[tuple[str, str, date]]:
        return self._sync_slots()

    @property
    def active_routes(self) -> list[tuple[str, str]]:
        return self._get_routes()

    def get_candidates(self, limit: int = 1) -> list[Query]:
        now = self._clock()
        recheck_s = float(self.s.bg_collect_recheck_hours * 3600.0)
        today = self._today()

        if isinstance(self.history, PriceHistory):
            return self.history.collect_slot_candidates(
                limit=limit,
                today=today,
                now=now,
                recheck_seconds=recheck_s,
                top_routes=self.s.bg_collect_top_routes,
                seed_routes=self.s.bg_collect_seed_routes,
                horizons_days=self.s.bg_collect_horizons_days,
                slots=self._slots,
                mixed_trips=self.s.bg_collect_mixed_trips,
            )

        return self.history.collect_candidates(
            limit=limit,
            today=today,
            now=now,
            recheck_seconds=recheck_s,
        )

    def collect_candidates(self, limit: int = 1) -> list[Query]:
        """Алиас для get_candidates."""
        return self.get_candidates(limit=limit)

    def _reserve_next(self) -> Query | None:
        candidates = self.get_candidates(limit=1)
        if not candidates:
            return None
        q = candidates[0]
        if isinstance(self.history, PriceHistory):
            # Попытка списывается до запроса независимо от ответа продавцов.
            self._check_date()
            used = self.history.mark_bg_slot_checked(
                q.origin, q.destination, q.depart, self._clock(),
                adults=q.adults, return_date=q.return_date,
                day=self._cur_date, budget=self.s.bg_collect_max_per_day,
                recheck_seconds=self.s.bg_collect_recheck_hours * 3600,
            )
            if used is None:
                return None
            self._done_today = used
        return q

    async def run_once(self) -> bool:
        """Один шаг фонового сбора в часы простоя."""
        # Одновременные вызовы выбирают разные слоты. Сеть и запись результатов
        # остаются за пределами блокировки, SQLite не занимает цикл событий.
        async with self._selection_lock:
            if self.done_today >= self.s.bg_collect_max_per_day or not self.is_idle():
                return False
            try:
                q = await asyncio.to_thread(self._reserve_next)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("ошибка выбора или резервирования фонового поиска")
                return False
            if q is None:
                return False

        try:
            results = await self.search_fn(q)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ошибка фонового поиска")
            return False

        # Наблюдение доступно с окончания поиска. До этого момента могли прийти и данные API.
        observed_at = self._clock()
        try:
            if results:
                results = [
                    replace(r, offers=[o for o in r.offers if o.currency == q.currency
                                       and matches_forecast_trip(q.depart, q.return_date, o)])
                    for r in results
                ]
                assign_ids(results, now=observed_at)
            await asyncio.to_thread(self.history.annotate, q, results, observed_at)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ошибка записи результатов фонового поиска")

        if not isinstance(self.history, PriceHistory):
            self._check_date()
            self._done_today += 1
        return True

    async def run_forever(self) -> None:
        """Бесконечный цикл: первый запуск через interval, затем каждые interval минут."""
        while True:
            try:
                interval = max(0.0, float(self.s.bg_collect_interval_minutes * 60))
                await asyncio.sleep(interval)
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("ошибка в цикле фонового сбора")
