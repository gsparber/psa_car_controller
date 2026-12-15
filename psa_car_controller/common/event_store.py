"""The events of common/events.py in the table "events" of info.db, so they survive a restart, a crash and a power cut.

Each event is written and committed when it happens, on its own connection: the shared one of Database runs the
callbacks that reload the trips at every change, and an event isn't one of those. WAL with synchronous=FULL makes a
committed row last through a power cut. A repeat of the same event only counts up its row. Rows older than
KEEP_DAYS go away at the start and once a day.
"""
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

KEEP_DAYS = 90
BUSY_TIMEOUT_MS = 2000
PRUNE_EVERY_S = 24 * 3600

COLUMNS = "id, at, first_at, category, level, vin, message, count, same_as"


def _to_text(date: Optional[datetime]) -> Optional[str]:
    return date.astimezone(timezone.utc).isoformat(timespec="microseconds") if date else None


def _from_text(text: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(text) if text else None


class EventStore:
    def __init__(self, db_file: str, keep_days: int = KEEP_DAYS):
        self.db_file = db_file
        self.keep_days = keep_days
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_file, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000,
                                     isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        # FULL: the WAL is synced at each commit, a committed event is there after a power cut
        self._conn.execute("PRAGMA synchronous=FULL;")
        self._conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT,
                              at TEXT NOT NULL, first_at TEXT, category TEXT NOT NULL, level TEXT NOT NULL,
                              vin TEXT, message TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1, same_as TEXT);""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS events_at ON events(at);")
        self._pruned_at = 0.0

    def add(self, event) -> int:
        """Writes a new event, returns the id of its row."""
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO events(at, first_at, category, level, vin, message, count, same_as) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                (_to_text(event.at), _to_text(event.first_at), event.category, event.level, event.vin, event.message,
                 event.count, event.same_as))
            return cursor.lastrowid

    def update(self, row_id: int, event) -> bool:
        """A repeat of the event of row_id: its time, count and text. False when the row is gone."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE events SET at = ?, first_at = ?, count = ?, level = ?, message = ? WHERE id = ?;",
                (_to_text(event.at), _to_text(event.first_at), event.count, event.level, event.message, row_id))
            return cursor.rowcount == 1

    def rows(self, since: Optional[datetime] = None, categories: Optional[Iterable[str]] = None,
             limit: Optional[int] = None) -> List[Tuple]:
        """(id, at, first_at, category, level, vin, message, count, same_as), newest first."""
        sql, params = f"SELECT {COLUMNS} FROM events", []
        conditions = []
        if since is not None:
            conditions.append("at >= ?")
            params.append(_to_text(since))
        if categories is not None:
            categories = list(categories)
            conditions.append(f"category IN ({','.join('?' * len(categories))})")
            params += categories
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [(row[0], _from_text(row[1]), _from_text(row[2]), *row[3:]) for row in rows]

    def prune(self, now: Optional[datetime] = None) -> int:
        """Deletes the events older than keep_days, returns how many."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            cursor = self._conn.execute("DELETE FROM events WHERE at < ?;",
                                        (_to_text(now - timedelta(days=self.keep_days)),))
            self._pruned_at = now.timestamp()
            return cursor.rowcount

    def prune_if_due(self, now: Optional[datetime] = None):
        now = now or datetime.now(timezone.utc)
        if now.timestamp() - self._pruned_at >= PRUNE_EVERY_S:
            removed = self.prune(now)
            if removed:
                logger.info("Removed %d events older than %d days", removed, self.keep_days)

    def clear(self):
        with self._lock:
            self._conn.execute("DELETE FROM events;")

    def close(self):
        with self._lock:
            self._conn.close()
