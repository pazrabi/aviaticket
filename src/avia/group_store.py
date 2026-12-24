"""Совместные поездки. Подписка и её групповая карточка меняются в одной транзакции."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass

from .clouds.content import Change
from .clouds.tracking import Notice
from .criteria import SearchCriteria
from .models import Offer, OfferAlt, Query
from .subscriptions import Subscription, SubscriptionStore, criteria_to_json

GROUP_LIMIT = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS group_trips (
    sub_id INTEGER PRIMARY KEY REFERENCES subscriptions(id),
    owner_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    message_id INTEGER,
    observed_at REAL,
    available INTEGER NOT NULL DEFAULT 0,
    baseline INTEGER
);
CREATE TABLE IF NOT EXISTS group_buyers (
    sub_id INTEGER NOT NULL REFERENCES group_trips(sub_id),
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (sub_id, user_id)
);
CREATE TRIGGER IF NOT EXISTS group_trip_ended AFTER UPDATE OF active ON subscriptions
WHEN OLD.active = 1 AND NEW.active = 0 AND OLD.chat_id < 0
     AND EXISTS (SELECT 1 FROM group_trips WHERE sub_id = OLD.id)
BEGIN
    DELETE FROM group_buyers WHERE sub_id = OLD.id;
    DELETE FROM subscription_cards WHERE sub_id = OLD.id;
END;
"""

_ACTIVE = """
    SELECT s.*, g.owner_id, g.thread_id, g.message_id, g.observed_at, g.available, g.baseline, c.payload
    FROM subscriptions s JOIN group_trips g ON g.sub_id = s.id
    LEFT JOIN subscription_cards c ON c.sub_id = s.id
    WHERE s.active = 1
"""


@dataclass(frozen=True)
class GroupTrip:
    sub: Subscription
    owner_id: int
    thread_id: int
    message_id: int | None
    buyers: dict[int, str]
    offer: Offer | None
    observed_at: float | None
    available: bool
    baseline: int | None


class GroupStore:
    def __init__(self, subs: SubscriptionStore) -> None:
        self.subs = subs
        with closing(subs._connect()) as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        # Блокируем запись до проверки лимита, дублей или числа отметок о покупке.
        with closing(self.subs._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _trip(self, db: sqlite3.Connection, row: sqlite3.Row) -> GroupTrip:
        sub = self.subs._row_to_sub(row)
        notice = Notice.load(sub.query(), row["payload"])
        offer = notice.event.current if notice else None
        if offer and offer.alts:
            try:
                offer.alts = [OfferAlt(**alt) for alt in offer.alts]
            except TypeError:
                offer.alts = None
        buyers = dict(
            db.execute("SELECT user_id, name FROM group_buyers WHERE sub_id = ? ORDER BY rowid", (sub.id,))
        )
        return GroupTrip(
            sub,
            row["owner_id"],
            row["thread_id"],
            row["message_id"],
            buyers,
            offer,
            row["observed_at"],
            bool(row["available"] and offer),
            row["baseline"],
        )

    @staticmethod
    def _active(db: sqlite3.Connection, sub_id: int) -> sqlite3.Row:
        row = db.execute(_ACTIVE + " AND s.id = ?", (sub_id,)).fetchone()
        if row is None:
            raise ValueError("Поездка уже завершена или удалена.")
        return row

    def get(self, sub_id: int) -> GroupTrip | None:
        with self._transaction(write=False) as db:
            row = db.execute(_ACTIVE + " AND s.id = ?", (sub_id,)).fetchone()
            return self._trip(db, row) if row else None

    def list_active(self, chat_id: int, thread_id: int) -> list[GroupTrip]:
        with self._transaction(write=False) as db:
            rows = db.execute(
                _ACTIVE + " AND s.chat_id = ? AND g.thread_id = ? ORDER BY s.id", (chat_id, thread_id)
            )
            return [self._trip(db, row) for row in rows]

    def list_by_owner(self, owner_id: int) -> list[GroupTrip]:
        with self._transaction(write=False) as db:
            rows = db.execute(
                _ACTIVE + " AND g.owner_id = ? ORDER BY s.id", (int(owner_id),)
            )
            return [self._trip(db, row) for row in rows]

    def _check_unique(
        self,
        db: sqlite3.Connection,
        chat_id: int,
        thread_id: int,
        query: Query,
        baggage_mode: str,
        criteria: SearchCriteria,
        flight_filter: str,
        skip_id: int | None = None,
        limit: int = GROUP_LIMIT,
    ) -> None:
        if baggage_mode not in {"any", "with", "without"}:
            raise ValueError("Выберите условие по багажу.")
        rows = db.execute(_ACTIVE + " AND s.chat_id = ?", (chat_id,)).fetchall()
        for row in rows:
            if row["thread_id"] != thread_id or row["id"] == skip_id:
                continue
            sub = self.subs._row_to_sub(row)
            if (
                sub.query() == query
                and sub.baggage_mode == baggage_mode
                and sub.criteria == criteria
                and sub.flight_filter == flight_filter
            ):
                raise ValueError("Эта поездка уже отслеживается. Откройте «Все поездки».")
        if skip_id is None and len(rows) >= limit:
            if limit == GROUP_LIMIT:
                raise ValueError("В беседе уже есть 3 поездки. Завершите одну, чтобы добавить новую.")
            word = "поездка" if limit % 10 == 1 and limit % 100 != 11 else (
                "поездки" if limit % 10 in (2, 3, 4) and limit % 100 not in (12, 13, 14) else "поездок"
            )
            raise ValueError(f"В беседе уже есть {limit} {word}. Завершите одну или подключите Aviaticket Plus.")

    def create(
        self,
        chat_id: int,
        thread_id: int,
        owner_id: int,
        query: Query,
        baggage_mode: str,
        criteria: SearchCriteria,
        flight_filter: str,
        offer: Offer,
        now: float,
        *,
        limit: int = GROUP_LIMIT,
    ) -> GroupTrip:
        if chat_id >= 0 or thread_id < 0 or owner_id <= 0:
            raise ValueError("Выберите беседу для отслеживания.")
        if query.currency != "RUB":
            raise ValueError("Для совместной поездки выберите цены в рублях.")
        if (
            not 1 <= query.adults <= 9
            or not query.origin
            or not query.destination
            or query.origin == query.destination
            or (query.return_date and query.return_date < query.depart)
        ):
            raise ValueError("Проверьте маршрут, даты и число пассажиров.")
        with self._transaction() as db:
            self._check_unique(
                db, chat_id, thread_id, query, baggage_mode, criteria, flight_filter, limit=limit
            )
            sub_id = db.execute(
                """INSERT INTO subscriptions (chat_id, origin, destination, depart, return_date, adults,
                       baggage_mode, criteria, created_at, notification_mode, flight_filter)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'drop', ?)""",
                (
                    chat_id,
                    query.origin,
                    query.destination,
                    query.depart.isoformat(),
                    query.return_date.isoformat() if query.return_date else None,
                    query.adults,
                    baggage_mode,
                    criteria_to_json(criteria),
                    now,
                    flight_filter,
                ),
            ).lastrowid
            db.execute(
                "INSERT INTO group_trips (sub_id, owner_id, thread_id) VALUES (?, ?, ?)",
                (sub_id, owner_id, thread_id),
            )
            self._observe(db, sub_id, query, offer, now, offer.price)
            return self._trip(db, self._active(db, sub_id))

    def set_message(self, sub_id: int, message_id: int) -> None:
        with self._transaction() as db:
            self._active(db, sub_id)
            db.execute("UPDATE group_trips SET message_id = ? WHERE sub_id = ?", (message_id, sub_id))

    def set_baseline(self, sub_id: int, value: int | None) -> None:
        """После успешной доставки уведомления обновляем базу без повторного замера."""
        with self._transaction() as db:
            self._active(db, sub_id)
            db.execute("UPDATE group_trips SET baseline = ? WHERE sub_id = ?", (value, sub_id))

    def purchase(self, sub_id: int, user_id: int, name: str, bought: bool) -> None:
        if user_id <= 0:
            raise ValueError("Отметьте покупку от своего имени.")
        with self._transaction() as db:
            row = self._active(db, sub_id)
            if not bought:
                db.execute("DELETE FROM group_buyers WHERE sub_id = ? AND user_id = ?", (sub_id, user_id))
                return
            buyers = db.execute("SELECT user_id FROM group_buyers WHERE sub_id = ?", (sub_id,)).fetchall()
            if any(b["user_id"] == user_id for b in buyers):
                return
            if len(buyers) >= row["adults"]:
                raise ValueError("Все пассажиры уже отметили покупку.")
            label = " ".join(name.split())[:32] or "Участник"
            db.execute(
                "INSERT INTO group_buyers (sub_id, user_id, name) VALUES (?, ?, ?)", (sub_id, user_id, label)
            )

    def update_settings(self, sub_id: int, mode: str, threshold: int | None) -> None:
        if mode not in {"drop", "changes", "budget", "silent"}:
            raise ValueError("Выберите режим уведомлений.")
        if (mode == "budget" and threshold is None) or (
            threshold is not None and (type(threshold) is not int or not 1 <= threshold <= 999_999_999)
        ):
            raise ValueError("Укажите общий бюджет в рублях.")
        with self._transaction() as db:
            self._active(db, sub_id)
            db.execute(
                "UPDATE subscriptions SET notification_mode = ?, threshold = ? WHERE id = ?",
                (mode, threshold, sub_id),
            )

    def update_filters(self, sub_id: int, baggage_mode: str, criteria: SearchCriteria) -> None:
        with self._transaction() as db:
            row = self._active(db, sub_id)
            sub = self.subs._row_to_sub(row)
            if (baggage_mode, criteria) == (sub.baggage_mode, sub.criteria):
                return
            self._check_unique(
                db,
                sub.chat_id,
                row["thread_id"],
                sub.query(),
                baggage_mode,
                criteria,
                sub.flight_filter,
                skip_id=sub_id,
            )
            # Новый набор условий начинает свою серию цен, отметки участников относятся к самой поездке.
            db.execute("DELETE FROM sub_prices WHERE sub_id = ?", (sub_id,))
            db.execute("DELETE FROM subscription_cards WHERE sub_id = ?", (sub_id,))
            db.execute(
                """UPDATE subscriptions SET baggage_mode = ?, criteria = ?, min_price = NULL,
                          last_checked_at = NULL, last_notified_at = NULL, last_notified_price = NULL,
                          last_notified_offer_id = NULL WHERE id = ?""",
                (baggage_mode, criteria_to_json(criteria), sub_id),
            )
            db.execute(
                "UPDATE group_trips SET observed_at = NULL, available = 0, baseline = NULL WHERE sub_id = ?",
                (sub_id,),
            )

    @staticmethod
    def _observe(
        db: sqlite3.Connection,
        sub_id: int,
        query: Query,
        offer: Offer | None,
        now: float,
        baseline: int | None,
    ) -> None:
        if offer is not None:
            if offer.currency != query.currency or offer.price <= 0:
                raise ValueError("Нет подтверждённой цены в рублях.")
            payload = Notice("group", Change(query, offer)).dumps()
            # В личном уведомлении остаётся один продавец, в общей карточке можно выбрать ещё до пяти.
            if offer.alts:
                data = json.loads(payload)
                data["current"]["alts"] = [asdict(alt) for alt in offer.alts[:5]]
                payload = json.dumps(data, ensure_ascii=False)
            db.execute(
                "INSERT INTO subscription_cards (sub_id, payload) VALUES (?, ?) "
                "ON CONFLICT(sub_id) DO UPDATE SET payload = excluded.payload",
                (sub_id, payload),
            )
            db.execute(
                "INSERT INTO sub_prices (sub_id, price, currency, offer_id, observed_at) VALUES (?, ?, ?, ?, ?)",
                (sub_id, offer.price, offer.currency, offer.offer_id, now),
            )
            db.execute(
                "UPDATE subscriptions SET min_price = MIN(COALESCE(min_price, ?), ?) WHERE id = ?",
                (offer.price, offer.price, sub_id),
            )
        db.execute("UPDATE subscriptions SET last_checked_at = ? WHERE id = ?", (now, sub_id))
        db.execute(
            "UPDATE group_trips SET observed_at = COALESCE(?, observed_at), available = ?, baseline = ? WHERE sub_id = ?",
            (now if offer is not None else None, offer is not None, baseline, sub_id),
        )

    def observe(self, sub_id: int, offer: Offer | None, now: float, baseline: int | None) -> None:
        with self._transaction() as db:
            row = self._active(db, sub_id)
            sub = self.subs._row_to_sub(row)
            if sub.last_checked_at is not None and now < sub.last_checked_at:
                return
            self._observe(db, sub_id, sub.query(), offer, now, baseline)

    def deactivate(self, sub_id: int) -> None:
        with self._transaction() as db:
            self._active(db, sub_id)
            db.execute("UPDATE subscriptions SET active = 0 WHERE id = ?", (sub_id,))

    def remove_chat(self, chat_id: int) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE subscriptions SET active = 0 WHERE chat_id = ? AND active = 1 "
                "AND id IN (SELECT sub_id FROM group_trips)",
                (chat_id,),
            )

    def migrate(self, old_id: int, new_id: int) -> None:
        """При переходе в супергруппу старые номера сообщений нельзя использовать для правок."""
        if old_id >= 0 or new_id >= 0 or old_id == new_id:
            raise ValueError("Не удалось определить беседу.")
        with self._transaction() as db:
            old = db.execute(_ACTIVE + " AND s.chat_id = ?", (old_id,)).fetchall()
            for row in old:
                sub = self.subs._row_to_sub(row)
                self._check_unique(
                    db,
                    new_id,
                    row["thread_id"],
                    sub.query(),
                    sub.baggage_mode,
                    sub.criteria,
                    sub.flight_filter,
                )
                db.execute("UPDATE subscriptions SET chat_id = ? WHERE id = ?", (new_id, sub.id))
                db.execute("UPDATE group_trips SET message_id = NULL WHERE sub_id = ?", (sub.id,))
