# src/timetable_checker/sms_storage.py
"""
What text alerts keep in the database: a record of every text, which the limits and the
budget are counted from, and how the last texts to each number went. The numbers
themselves are on the watches (see RequestStorage).

The record has only keyed hashes of the numbers. They are kept, because the limits would
otherwise start again for a number that is removed and added again.
"""

import sqlite3
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from .alert_links import address_id
from .request_storage import RequestStorage
from .sms_settings import SmsSettings

DAY_SECONDS = 24 * 60 * 60

# Twilio may deduct a text from the balance a little after sending it, so texts from
# shortly before a reading are subtracted from it as well
BALANCE_LAG_SECONDS = 10 * 60

# A watch that emails is over before its text is sent, so its number is needed a bit longer
KEEP_NUMBER_AFTER_ALERT = timedelta(hours=1)

WATCHES = RequestStorage.WATCH_REQUESTS_TABLE
PENDING_TEXT = RequestStorage.STATUS_PENDING_TEXT
NOTIFIED = RequestStorage.STATUS_NOTIFIED
PHONE_ONLY = f"{RequestStorage.PHONE_ONLY_PREFIX}%"

# The kind of text that is sent now. The table also has sign-in codes, which were texted
# until January 2027. They still count as spent, but not towards the limits on alerts.
ALERT = "alert"

# "person" is the hash of the number. An earlier version confirmed numbers with codes. It
# left two tables that aren't used any more. Its column "number" is kept, so that it still
# works if it is put back.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    person TEXT NOT NULL,
    number TEXT,
    cost INTEGER NOT NULL,
    sent_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sms_sends_person ON sms_sends(person);
CREATE INDEX IF NOT EXISTS idx_sms_sends_sent_at ON sms_sends(sent_at);
CREATE TABLE IF NOT EXISTS sms_numbers (
    person TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    last_sid TEXT
);
DROP TABLE IF EXISTS sms_phones;
DROP TABLE IF EXISTS sms_codes
"""


class Refusal(Enum):
    OFF = auto()
    PAUSED = auto()
    USED_UP = auto()  # the budget or the Twilio balance
    DAILY_LIMIT_ALL = auto()
    DAILY_LIMIT = auto()
    TOTAL_LIMIT = auto()  # the only one that never passes


@dataclass(frozen=True)
class Balance:
    amount: int
    read_at: float


@dataclass(frozen=True)
class Reservation:
    """A text that is counted and about to be sent, and the watches it is for."""

    id: int
    wanted: set[int]
    text_only_ids: list[int]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _marks(values: Collection[int]) -> str:
    return ",".join("?" * len(values))


class SmsStorage:
    """Expects RequestStorage to have set up the database."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        with self._transaction() as conn:
            for statement in _SCHEMA.split(";"):
                conn.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """A transaction that no other thread or process can write during."""
        conn = sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA secure_delete = ON")  # overwrites deleted numbers
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        finally:
            conn.close()  # rolls back unless committed

    # --- Limits and spending ---

    @staticmethod
    def _spent(conn: sqlite3.Connection, since: float = 0) -> int:
        return conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM sms_sends WHERE sent_at >= ?", (since,)
        ).fetchone()[0]

    def spent(self) -> int:
        with self._transaction() as conn:
            return self._spent(conn)

    def _refusal(
        self,
        conn: sqlite3.Connection,
        phone: str | None,
        settings: SmsSettings,
        balance: Balance,
    ) -> Refusal | None:
        cost = settings.cost_per_text
        recent = self._spent(conn, balance.read_at - BALANCE_LAG_SECONDS)
        if (
            self._spent(conn) + cost > settings.budget
            or balance.amount - recent - cost < settings.min_balance
        ):
            return Refusal.USED_UP
        if phone is None:
            return None  # today's limit may well be over when a seat opens

        yesterday = time.time() - DAY_SECONDS
        total, today = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(sent_at > ?), 0) FROM sms_sends "
            "WHERE person = ? AND kind = ?",
            (yesterday, address_id(phone), ALERT),
        ).fetchone()
        if total >= settings.total_limit:
            return Refusal.TOTAL_LIMIT
        if today >= settings.daily_limit:
            return Refusal.DAILY_LIMIT
        today_all = conn.execute(
            "SELECT COUNT(*) FROM sms_sends WHERE sent_at > ? AND kind = ?",
            (yesterday, ALERT),
        ).fetchone()[0]
        return (
            Refusal.DAILY_LIMIT_ALL if today_all >= settings.daily_limit_all else None
        )

    def refusal(
        self, phone: str | None, settings: SmsSettings, balance: Balance
    ) -> Refusal | None:
        """Why no text can be sent now, to this number or, without one, to anybody."""
        with self._transaction() as conn:
            return self._refusal(conn, phone, settings, balance)

    def reserve(
        self,
        phone: str,
        request_ids: Collection[int],
        settings: SmsSettings,
        balance: Balance,
    ) -> Reservation | Refusal | None:
        """
        Records a text and its cost before it is sent, if every limit allows it. Marks
        its watches as texted, and those that it is the only alert for as notified. All
        of it is one transaction, so concurrent senders can't go over a limit together
        or send the same text, and a crash can't lead to the same text again.

        Returns None if none of the watches needs a text any more.
        """
        with self._transaction() as conn:
            wanted, text_only_ids = self._still_wanted(conn, phone, request_ids)
            if not wanted:
                return None
            if refusal := self._refusal(conn, phone, settings, balance):
                return refusal
            now = _now_iso()
            conn.execute(
                f"UPDATE {WATCHES} SET texted_at = ? WHERE id IN ({_marks(wanted)})",
                (now, *wanted),
            )
            conn.execute(
                f"UPDATE {WATCHES} SET status = ?, notified_at = ?, last_checked_at = ?, "
                f"notify_fail_count = 0 "
                f"WHERE status = ? AND id IN ({_marks(text_only_ids)})",
                (NOTIFIED, now, now, PENDING_TEXT, *text_only_ids),
            )
            sent = conn.execute(
                "INSERT INTO sms_sends (kind, person, cost, sent_at) "
                "VALUES (?, ?, ?, ?)",
                (ALERT, address_id(phone), settings.cost_per_text, time.time()),
            )
            return Reservation(sent.lastrowid, wanted, text_only_ids)

    def settle(self, reservation: Reservation, cost: int):
        """Corrects the cost of a text. It still counts towards the limits."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sms_sends SET cost = ? WHERE id = ?", (cost, reservation.id)
            )

    def release(self, reservation: Reservation, failed: bool):
        """
        Undoes reserve() for a text that was certainly not sent. If it failed because of
        the text or the number, its watches wait a little before the next try, and those
        that also email stay marked as texted: they go on with the email alone.
        """
        text_only_ids = reservation.text_only_ids
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_sends WHERE id = ?", (reservation.id,))
            if not failed:
                conn.execute(
                    f"UPDATE {WATCHES} SET texted_at = NULL "
                    f"WHERE id IN ({_marks(reservation.wanted)})",
                    (*reservation.wanted,),
                )
            conn.execute(
                f"UPDATE {WATCHES} SET status = ?, notified_at = NULL, "
                f"notify_fail_count = ?, last_notify_attempt_at = ? "
                f"WHERE status = ? AND id IN ({_marks(text_only_ids)})",
                (
                    PENDING_TEXT,
                    int(failed),
                    _now_iso() if failed else None,
                    NOTIFIED,
                    *text_only_ids,
                ),
            )

    # --- Numbers ---

    def still_wanted(self, phone: str, request_ids: Collection[int]) -> set[int]:
        """Which of the watches still have this number and need its text."""
        with self._transaction() as conn:
            return self._still_wanted(conn, phone, request_ids)[0]

    @staticmethod
    def _still_wanted(
        conn: sqlite3.Connection, phone: str, request_ids: Collection[int]
    ) -> tuple[set[int], list[int]]:
        """
        Which of the watches still have this number and need its text: pending ones that
        only text, and those with an address that weren't texted yet. The latter were
        just emailed, or are still pending because that isn't possible now.

        Also returns all pending watches that only text and that this text covers. Those
        can include others than the given ones: a section can be on one of them and on a
        watch with an email address, and an opening is never texted twice. So a watch
        with an address is left out if the other one was texted since it has the number.
        """
        wanted = {
            row["id"]
            for row in conn.execute(
                f"SELECT id FROM {WATCHES} AS watch WHERE phone = ? "
                f"AND id IN ({_marks(request_ids)}) "
                "AND (status = ? OR (status IN (?, ?) AND texted_at IS NULL "
                "AND email NOT LIKE ? "
                f"AND NOT EXISTS (SELECT 1 FROM {WATCHES} AS old "
                "WHERE old.email = ? AND old.term_id = watch.term_id "
                "AND old.section_key = watch.section_key AND old.status = ? "
                "AND old.notified_at > watch.phone_agreed_at)))",
                (
                    phone,
                    *request_ids,
                    PENDING_TEXT,
                    RequestStorage.STATUS_PENDING,
                    NOTIFIED,
                    PHONE_ONLY,
                    RequestStorage.phone_person(phone),
                    NOTIFIED,
                ),
            )
        }
        text_only = conn.execute(
            f"SELECT id FROM {WATCHES} WHERE phone = ? AND status = ? "
            "AND (term_id, section_key) IN (SELECT term_id, section_key "
            f"FROM {WATCHES} WHERE id IN ({_marks(wanted)}))",
            (phone, PENDING_TEXT, *wanted),
        )
        return wanted, [row["id"] for row in text_only]

    def last_text(self, phone: str) -> tuple[int, str | None]:
        """
        How many texts in a row didn't arrive, and the Twilio ID of the last one, until
        its delivery has been looked at.
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT failures, last_sid FROM sms_numbers WHERE person = ?",
                (address_id(phone),),
            ).fetchone()
            return (row["failures"], row["last_sid"]) if row else (0, None)

    def record_delivery(self, phone: str, failures: int, last_sid: str | None):
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sms_numbers (person, failures, last_sid) "
                "VALUES (?, ?, ?)",
                (address_id(phone), failures, last_sid),
            )

    def remove_number(self, phone: str, status: str):
        """
        Deletes a number from all its watches. Those with an email address go on with
        that, and pending ones without get the given status.
        """
        with self._transaction() as conn:
            conn.execute(
                f"UPDATE {WATCHES} SET phone = NULL, phone_agreed_at = NULL, "
                "status = CASE status WHEN ? THEN ? ELSE status END WHERE phone = ?",
                (PENDING_TEXT, status, phone),
            )
            conn.execute(
                "DELETE FROM sms_numbers WHERE person = ?", (address_id(phone),)
            )

    def clean_up(self):
        """Deletes the numbers of watches that are over."""
        alerted_before = (datetime.now(UTC) - KEEP_NUMBER_AFTER_ALERT).isoformat()
        with self._transaction() as conn:
            conn.execute(
                f"UPDATE {WATCHES} SET phone = NULL, phone_agreed_at = NULL "
                f"WHERE phone IS NOT NULL AND NOT {RequestStorage.IS_PENDING} "
                "AND (notified_at IS NULL OR notified_at < ?)",
                (alerted_before,),
            )
