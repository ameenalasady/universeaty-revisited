# src/timetable_checker/email_quota.py

import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

log = logging.getLogger(__name__)

_DAY_SECONDS = 24 * 60 * 60


def _today_start() -> float:
    """The last midnight in UTC."""
    return time.time() // _DAY_SECONDS * _DAY_SECONDS


class DailyQuota:
    """
    Counts the emails handed to one provider since midnight UTC, which is when
    Resend resets its daily quota. The count is kept in SQLite so that it survives
    a restart. It can be lower than the provider's own count, which may include
    other emails; the provider then refuses ours and the caller has to handle that.
    """

    def __init__(self, provider: str, limit: int, db_path: str):
        self._provider = provider
        self._limit = limit
        self._db_path = db_path
        self._lock = threading.Lock()
        self._table_ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
        if not self._table_ready:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS email_provider_sends ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "provider TEXT NOT NULL, "
                "sent_at REAL NOT NULL)"
            )
            self._table_ready = True
        return conn

    def _count(self, conn: sqlite3.Connection) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM email_provider_sends "
            "WHERE provider = ? AND sent_at >= ?",
            (self._provider, _today_start()),
        ).fetchone()[0]

    def has_room(self, keep_free: int = 0) -> bool:
        """Whether an email could be sent now while leaving `keep_free` unused."""
        try:
            with self._lock, closing(self._connect()) as conn:
                return self._count(conn) < self._limit - keep_free
        except sqlite3.Error as e:
            log.error(f"Could not read the daily email count: {e}")
            return False

    def reserve(self, keep_free: int = 0) -> int | None:
        """
        Counts one email before it is sent, so that concurrent senders can't go
        over the limit together. Returns an id for release(), or None if there is
        no room or the count can't be stored.
        """
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM email_provider_sends WHERE sent_at < ?",
                    (_today_start(),),
                )
                reservation = None
                if self._count(conn) < self._limit - keep_free:
                    reservation = conn.execute(
                        "INSERT INTO email_provider_sends (provider, sent_at) "
                        "VALUES (?, ?)",
                        (self._provider, time.time()),
                    ).lastrowid
                conn.execute("COMMIT")
                return reservation
        except sqlite3.Error as e:
            log.error(f"Could not update the daily email count: {e}")
            return None

    def release(self, reservation: int):
        """Gives back a reservation whose email was certainly not accepted."""
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute(
                    "DELETE FROM email_provider_sends WHERE id = ?", (reservation,)
                )
        except sqlite3.Error as e:
            log.error(f"Could not correct the daily email count: {e}")


class LimitRefusal:
    """
    Remembers when a provider last refused an email because of its sending limit, until
    it accepts one again. Only the notice on the website uses this. A copy in SQLite
    makes the notice survive a restart; it is only written when something changes.
    """

    def __init__(self, provider: str, db_path: str):
        self._provider = provider
        self._db_path = db_path
        self._lock = threading.Lock()
        self._refused_at: float | None = None
        self._is_loaded = False

    def _execute(self, sql: str, *values) -> tuple | None:
        with closing(
            sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
        ) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS email_limit_refusals ("
                "provider TEXT PRIMARY KEY, "
                "refused_at REAL NOT NULL)"
            )
            return conn.execute(sql, values).fetchone()

    def _load(self):
        """Reads the copy from before a restart, once. The caller holds the lock."""
        if self._is_loaded:
            return
        self._is_loaded = True
        if not os.path.exists(self._db_path):
            return
        try:
            row = self._execute(
                "SELECT refused_at FROM email_limit_refusals WHERE provider = ?",
                self._provider,
            )
            self._refused_at = row[0] if row else None
        except sqlite3.Error as e:
            log.error(f"Could not read whether a sending limit is reached: {e}")

    def record(self):
        with self._lock:
            self._is_loaded = True
            self._refused_at = time.time()
            try:
                self._execute(
                    "INSERT OR REPLACE INTO email_limit_refusals "
                    "(provider, refused_at) VALUES (?, ?)",
                    self._provider,
                    self._refused_at,
                )
            except sqlite3.Error as e:
                log.error(f"Could not store that a sending limit is reached: {e}")

    def clear(self):
        with self._lock:
            self._load()
            if self._refused_at is None:
                return
            self._refused_at = None
            try:
                self._execute(
                    "DELETE FROM email_limit_refusals WHERE provider = ?",
                    self._provider,
                )
            except sqlite3.Error as e:
                log.error(f"Could not store that a sending limit is over: {e}")

    def still_counts(self, pause_seconds: int, resets_daily: bool) -> bool:
        """
        Whether there was a refusal that nothing has made outdated yet.

        Args:
            pause_seconds: How long the provider is left alone after a refusal.
            resets_daily: Whether a daily quota starts again at midnight UTC, so that
                          a refusal from the day before says nothing about today.
                          Otherwise it counts for 24 hours, the longest that Gmail's
                          limit lasts.
        """
        now = time.time()
        if resets_daily:
            oldest = min(_today_start(), now - pause_seconds)
        else:
            oldest = now - _DAY_SECONDS
        with self._lock:
            self._load()
            return self._refused_at is not None and self._refused_at >= oldest
