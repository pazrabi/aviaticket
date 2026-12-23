from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Callable

from .criteria import SearchCriteria
from .models import Offer, Query, SiteResult

log = logging.getLogger("avia.store")


@dataclass
class SearchSnapshot:
    """Снимок последнего поиска для конкретного чата."""

    query: Query
    results: list[SiteResult]
    baggage_mode: str
    created_at: float
    flat: list[Offer]
    criteria: SearchCriteria = field(default_factory=SearchCriteria)
    pool: list[Offer] = field(default_factory=list)
    shown: int = 0
    view: str = "full"
    dropped_baggage: int = 0
    dropped_criteria: int = 0
    result_id: str | None = None
    initial_count: int | None = None
    previous_best: Offer | None = None
    history_hint: str | None = None

    def offer_by_number(self, n: int) -> Offer | None:
        """Возвращает билет по сквозному номеру из отчёта (нумерация с 1)."""
        if 1 <= n <= len(self.flat):
            return self.flat[n - 1]
        return None


class ResultStore:
    """Бот работает в один процесс, поэтому выдачу для кнопок держим в памяти.

    Параметры для истории поиска и отслеживания цен хранятся в SQLite.
    """

    def __init__(self, ttl: float = 1800.0, clock: Callable[[], float] = time.time) -> None:
        self._ttl = ttl
        self._clock = clock
        self.on_search: Callable[[int, Query, str, SearchCriteria], None] | None = None
        self._data: dict[int | str, SearchSnapshot] = {}
        self._queries: dict[int | str, dict[str, tuple[Query, str, SearchCriteria]]] = {}

    def put(
        self,
        chat_id: int | str,
        query: Query,
        results: list[SiteResult],
        baggage_mode: str,
        flat: list[Offer],
        criteria: SearchCriteria | None = None,
        pool: list[Offer] | None = None,
        shown: int = 0,
        view: str = "full",
        dropped_baggage: int = 0,
        dropped_criteria: int = 0,
        result_id: str | None = None,
        history_hint: str | None = None,
    ) -> SearchSnapshot:
        """Сохраняет снимок поиска чата."""
        snapshot = SearchSnapshot(
            query=query,
            results=results,
            baggage_mode=baggage_mode,
            created_at=self._clock(),
            flat=flat,
            criteria=SearchCriteria() if criteria is None else criteria,
            pool=[] if pool is None else pool,
            shown=shown,
            view=view,
            dropped_baggage=dropped_baggage,
            dropped_criteria=dropped_criteria,
            result_id=result_id,
            initial_count=len(flat) if view == "compact" else None,
            history_hint=history_hint,
        )
        previous = self._data.get(chat_id)
        if previous is not None:
            self._remember_query(chat_id, previous)
            if (previous.query == query and previous.criteria == snapshot.criteria
                    and previous.baggage_mode == baggage_mode
                    and snapshot.created_at - previous.created_at <= self._ttl):
                # Ранняя и полная выдачи одного поиска — один замер.
                if result_id and previous.result_id == result_id:
                    snapshot.previous_best = previous.previous_best
                else:
                    snapshot.previous_best = min(
                        (o for o in previous.pool if o.currency == query.currency),
                        key=lambda o: o.price, default=None,
                    )
        self._data[chat_id] = snapshot
        self._remember_query(chat_id, snapshot)
        # Раннее табло и окончательная выдача имеют один id. Перерисовка, истечение TTL
        # и загрузка старого снимка не должны возвращать удалённую пользователем запись.
        if self.on_search and result_id and (previous is None or previous.result_id != result_id):
            try:
                self.on_search(int(chat_id), query, baggage_mode, snapshot.criteria)
            except (sqlite3.Error, ValueError):
                log.exception("Не удалось сохранить запрос в истории поиска")
        return snapshot

    def _remember_query(self, chat_id: int | str, snapshot: SearchSnapshot) -> None:
        if snapshot.result_id is not None:
            self.remember_query(chat_id, snapshot.result_id, snapshot.query, snapshot.baggage_mode, snapshot.criteria)

    def remember_query(
        self, chat_id: int | str, result_id: str, query: Query, baggage_mode: str, criteria: SearchCriteria,
    ) -> None:
        queries = self._queries.setdefault(chat_id, {})
        queries[result_id] = (query, baggage_mode, criteria)
        if len(queries) > 10:
            del queries[next(iter(queries))]

    def parameters(self, chat_id: int | str, result_id: str) -> tuple[Query, str, SearchCriteria] | None:
        snap = self._data.get(chat_id)
        if snap is not None and snap.result_id == result_id:
            return snap.query, snap.baggage_mode, snap.criteria
        return self._queries.get(chat_id, {}).get(result_id)

    def get(self, chat_id: int | str) -> SearchSnapshot | None:
        """Возвращает снимок поиска или None, если он устарел (запись удаляется)."""
        snapshot = self._data.get(chat_id)
        if snapshot is None:
            return None
        if self._clock() - snapshot.created_at > self._ttl:
            self._remember_query(chat_id, snapshot)
            del self._data[chat_id]
            return None
        return snapshot
