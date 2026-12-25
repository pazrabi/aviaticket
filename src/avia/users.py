"""Пользователи бота: регистрация по Telegram id и дневной лимит поисков (SQLite)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id         INTEGER PRIMARY KEY,
    username      TEXT,
    first_name    TEXT,
    created_at    REAL NOT NULL,
    last_seen_at  REAL NOT NULL,
    blocked       INTEGER NOT NULL DEFAULT 0,
    search_day    TEXT,
    search_count  INTEGER NOT NULL DEFAULT 0,
    total_searches INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS display_settings (
    tg_id INTEGER PRIMARY KEY,
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broadcasts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id    INTEGER NOT NULL,
    audience    TEXT NOT NULL,
    total       INTEGER NOT NULL DEFAULT 0,
    delivered   INTEGER NOT NULL DEFAULT 0,
    blocked     INTEGER NOT NULL DEFAULT 0,
    errors      INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    revoked_at  REAL
);
CREATE TABLE IF NOT EXISTS broadcast_messages (
    broadcast_id INTEGER NOT NULL,
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    PRIMARY KEY (broadcast_id, chat_id)
);
"""


def _search_day(ts: float) -> str:
    """Местные сутки, за которые засчитан поиск (users.search_day)."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


@dataclass
class User:
    tg_id: int
    username: str | None
    first_name: str | None
    created_at: float
    last_seen_at: float
    blocked: bool
    total_searches: int
    search_day: str | None = None
    search_count: int = 0

    def searches_today(self, now: float | None = None) -> int:
        day = _search_day(time.time() if now is None else now)
        return self.search_count if self.search_day == day else 0


class UserStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20)
        conn.execute("PRAGMA busy_timeout = 20000")
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row(row: sqlite3.Row) -> User:
        keys = row.keys()
        return User(
            tg_id=int(row["tg_id"]),
            username=row["username"],
            first_name=row["first_name"],
            created_at=float(row["created_at"]),
            last_seen_at=float(row["last_seen_at"]),
            blocked=bool(row["blocked"]),
            total_searches=int(row["total_searches"]),
            search_day=row["search_day"] if "search_day" in keys else None,
            search_count=int(row["search_count"]) if "search_count" in keys and row["search_count"] is not None else 0,
        )

    def register(self, tg_id: int, username: str | None = None, first_name: str | None = None,
                 now: float | None = None) -> User:
        """Создаёт пользователя при первом обращении, иначе обновляет имя и время визита."""
        ts = time.time() if now is None else now
        with self._connect() as db:
            db.execute(
                "INSERT INTO users (tg_id, username, first_name, created_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tg_id) DO UPDATE SET username = excluded.username, "
                "first_name = excluded.first_name, last_seen_at = excluded.last_seen_at",
                (int(tg_id), username, first_name, ts, ts),
            )
            row = db.execute("SELECT * FROM users WHERE tg_id = ?", (int(tg_id),)).fetchone()
        return self._row(row)

    def get(self, tg_id: int) -> User | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM users WHERE tg_id = ?", (int(tg_id),)).fetchone()
        return self._row(row) if row else None

    def find_by_username(self, username: str) -> User | None:
        """Поиск пользователя по @username без учёта регистра."""
        clean = username.strip()
        for prefix in ("https://t.me/", "http://t.me/", "t.me/", "@"):
            if clean.lower().startswith(prefix):
                clean = clean[len(prefix):]
        clean = clean.strip().lstrip("@").rstrip("/")
        if not clean:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM users WHERE username IS NOT NULL AND LOWER(username) = LOWER(?) "
                "ORDER BY last_seen_at DESC LIMIT 1",
                (clean,),
            ).fetchone()
        return self._row(row) if row else None

    def display_settings(self, tg_id: int) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT settings FROM display_settings WHERE tg_id = ?", (tg_id,)).fetchone()
            return row[0] if row else None

    def set_display_settings(self, tg_id: int, value: str) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO display_settings(tg_id, settings) VALUES (?, ?) "
                       "ON CONFLICT(tg_id) DO UPDATE SET settings = excluded.settings", (tg_id, value))

    def set_blocked(self, tg_id: int, blocked: bool) -> bool:
        with self._connect() as db:
            cur = db.execute("UPDATE users SET blocked = ? WHERE tg_id = ?", (1 if blocked else 0, int(tg_id)))
        return cur.rowcount > 0

    def count(self) -> int:
        with self._connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def try_use_search(self, tg_id: int, daily_limit: int, now: float | None = None) -> bool:
        """Засчитывает поиск за сегодня; False, если дневной лимит исчерпан (0 = без лимита)."""
        ts = time.time() if now is None else now
        day = _search_day(ts)
        with self._connect() as db:
            row = db.execute("SELECT search_day, search_count FROM users WHERE tg_id = ?", (int(tg_id),)).fetchone()
            if row is None:
                return True
            count = int(row["search_count"]) if row["search_day"] == day else 0
            if daily_limit > 0 and count >= daily_limit:
                return False
            db.execute(
                "UPDATE users SET search_day = ?, search_count = ?, total_searches = total_searches + 1 "
                "WHERE tg_id = ?",
                (day, count + 1, int(tg_id)),
            )
        return True

    def charge_search(self, tg_id: int, daily_limit: int, now: float | None = None) -> float | None:
        """Списывает попытку, как try_use_search; возвращает момент списания для refund_search.

        None — дневной лимит исчерпан, ничего не списано.
        """
        ts = time.time() if now is None else now
        return ts if self.try_use_search(tg_id, daily_limit, now=ts) else None

    def refund_search(self, tg_id: int, charged_at: float) -> None:
        """Возвращает попытку, которую try_use_search списал в момент charged_at.

        Счёт дня уменьшается, только если в строке ещё день списания: поиск на стыке суток
        не трогает счёт нового дня. Всего поисков уменьшается в любом случае. Оба не ниже 0;
        нет строки — ничего не делает.
        """
        with self._connect() as db:
            db.execute(
                "UPDATE users SET "
                "search_count = CASE WHEN search_day = ? AND search_count > 0 "
                "THEN search_count - 1 ELSE search_count END, "
                "total_searches = MAX(total_searches - 1, 0) "
                "WHERE tg_id = ?",
                (_search_day(charged_at), int(tg_id)),
            )

    def stats(self, today: str | None = None) -> dict[str, int]:
        """Сводка для администратора: людей всего, активных сегодня, заблокированных, поисков всего."""
        day = today or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(blocked), 0) AS b, COALESCE(SUM(total_searches), 0) AS s, "
                "COALESCE(SUM(CASE WHEN search_day = ? THEN search_count ELSE 0 END), 0) AS today "
                "FROM users",
                (day,),
            ).fetchone()
        return {"users": int(row["n"]), "blocked": int(row["b"]), "searches": int(row["s"]), "today": int(row["today"])}

    def recent(self, limit: int = 10) -> list[User]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM users ORDER BY last_seen_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def count_since_created(self, ts: float) -> int:
        """Число пользователей, созданных начиная с ts."""
        with self._connect() as db:
            row = db.execute("SELECT COUNT(*) FROM users WHERE created_at >= ?", (float(ts),)).fetchone()
            return int(row[0]) if row else 0

    def count_active_since(self, ts: float) -> int:
        """Число пользователей, заходивших начиная с ts."""
        with self._connect() as db:
            row = db.execute("SELECT COUNT(*) FROM users WHERE last_seen_at >= ?", (float(ts),)).fetchone()
            return int(row[0]) if row else 0

    def top_searchers(self, limit: int = 5) -> list[User]:
        """Топ пользователей по суммарному числу поисков."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM users ORDER BY total_searches DESC, last_seen_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row(r) for r in rows]

    def searches_today(self, tg_id: int, now: float | None = None) -> int:
        user = self.get(tg_id)
        return user.searches_today(now) if user else 0

    def find(self, query: str) -> User | None:
        """Поиск пользователя по числовому tg_id или @username (без учёта регистра)."""
        q = (query or "").strip()
        if not q:
            return None
        if q.lstrip("-").isdigit():
            return self.get(int(q))
        uname = q.lstrip("@").strip()
        if not uname:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) ORDER BY last_seen_at DESC LIMIT 1",
                (uname,),
            ).fetchone()
        return self._row(row) if row else None

    def recent_page(self, offset: int = 0, limit: int = 8) -> tuple[list[User], int]:
        """Страница последних активных пользователей и общее число записей."""
        off = max(0, int(offset))
        lim = max(1, int(limit))
        with self._connect() as db:
            total = int(db.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            rows = db.execute(
                "SELECT * FROM users ORDER BY last_seen_at DESC LIMIT ? OFFSET ?",
                (lim, off),
            ).fetchall()
        return [self._row(r) for r in rows], total

    def all_active_ids(self) -> list[int]:
        """Все tg_id пользователей без блокировки."""
        with self._connect() as db:
            rows = db.execute("SELECT tg_id FROM users WHERE blocked = 0 ORDER BY tg_id").fetchall()
        return [int(r["tg_id"]) for r in rows]

    def active_since_ids(self, ts: float) -> list[int]:
        """Незаблокированные пользователи, активные начиная с ts."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT tg_id FROM users WHERE blocked = 0 AND last_seen_at >= ? ORDER BY tg_id",
                (float(ts),),
            ).fetchall()
        return [int(r["tg_id"]) for r in rows]

    def sleeping_before_ids(self, ts: float) -> list[int]:
        """Незаблокированные пользователи, не заходившие с момента ts."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT tg_id FROM users WHERE blocked = 0 AND last_seen_at < ? ORDER BY tg_id",
                (float(ts),),
            ).fetchall()
        return [int(r["tg_id"]) for r in rows]

    def create_broadcast(self, admin_id: int, audience: str, total: int, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._connect() as db:
            cur = db.execute(
                "INSERT INTO broadcasts (admin_id, audience, total, created_at) VALUES (?, ?, ?, ?)",
                (int(admin_id), str(audience), int(total), ts),
            )
            return int(cur.lastrowid)

    def record_broadcast_message(self, broadcast_id: int, chat_id: int, message_id: int) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO broadcast_messages (broadcast_id, chat_id, message_id) VALUES (?, ?, ?)",
                (int(broadcast_id), int(chat_id), int(message_id)),
            )

    def finish_broadcast(self, broadcast_id: int, delivered: int, blocked: int, errors: int) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE broadcasts SET delivered = ?, blocked = ?, errors = ? WHERE id = ?",
                (int(delivered), int(blocked), int(errors), int(broadcast_id)),
            )

    def last_revocable_broadcast(self) -> dict[str, int | float | str] | None:
        """Последняя неотозванная рассылка с сохранёнными сообщениями."""
        with self._connect() as db:
            row = db.execute(
                "SELECT b.id, b.admin_id, b.audience, b.total, b.delivered, b.created_at, "
                "(SELECT COUNT(*) FROM broadcast_messages m WHERE m.broadcast_id = b.id) AS msg_count "
                "FROM broadcasts b WHERE b.revoked_at IS NULL "
                "AND EXISTS (SELECT 1 FROM broadcast_messages m WHERE m.broadcast_id = b.id) "
                "ORDER BY b.id DESC LIMIT 1"
            ).fetchone()
        if row is None or int(row["msg_count"]) <= 0:
            return None
        return {
            "id": int(row["id"]),
            "admin_id": int(row["admin_id"]),
            "audience": str(row["audience"]),
            "total": int(row["total"]),
            "delivered": int(row["delivered"]),
            "created_at": float(row["created_at"]),
            "message_count": int(row["msg_count"]),
        }

    def broadcast_messages(self, broadcast_id: int) -> list[tuple[int, int]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT chat_id, message_id FROM broadcast_messages WHERE broadcast_id = ?",
                (int(broadcast_id),),
            ).fetchall()
        return [(int(r["chat_id"]), int(r["message_id"])) for r in rows]

    def mark_broadcast_revoked(self, broadcast_id: int, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._connect() as db:
            db.execute("UPDATE broadcasts SET revoked_at = ? WHERE id = ?", (ts, int(broadcast_id)))
            db.execute("DELETE FROM broadcast_messages WHERE broadcast_id = ?", (int(broadcast_id),))

