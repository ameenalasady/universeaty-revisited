# src/timetable_checker/email_quota.py

import logging
import sqlite3
import threading
import time
from contextlib import closing

log = logging.getLogger(__name__)

_WINDOW_SECONDS = 24 * 60 * 60


class DailyQuota:
    """
    Counts the emails handed to one provider in the last 24 hours, in SQLite so
    the count survives a restart.

    The window is rolling because Brevo doesn't document when its day starts. At
    most `limit` emails in any 24 hours also means at most `limit` in any calendar
    day, whatever the time zone. Going over must be avoided rather than detected:
    Brevo accepts the extra emails and holds them back instead of refusing them.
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
            "WHERE provider = ? AND sent_at > ?",
            (self._provider, time.time() - _WINDOW_SECONDS),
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
                    "DELETE FROM email_provider_sends WHERE sent_at <= ?",
                    (time.time() - _WINDOW_SECONDS,),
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
