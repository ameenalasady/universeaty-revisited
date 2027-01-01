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
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from .alert_links import address_id
from .config import AUTH_TOKEN_EXPIRY_MINUTES
from .request_storage import RequestStorage, phone_code_token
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

# Kinds of texts. All are paid from the same budget, but each has limits of its own.
ALERT, CODE = "alert", "code"

# "person" is the hash of the number. An earlier version confirmed numbers with codes. It
# left two tables that aren't used any more, and maybe texts that count as spent. Its
# column "number" is kept, so that it still works if it is put back.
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
    NO_WATCHES = auto()  # only for codes


@dataclass(frozen=True)
class Balance:
    amount: int
    read_at: float


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _marks(values: list[int]) -> str:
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
        kind: str,
    ) -> Refusal | None:
        cost = settings.cost_per_text
        recent = self._spent(conn, balance.read_at - BALANCE_LAG_SECONDS)
        if (
            self._spent(conn) + cost > settings.budget
            or balance.amount - recent - cost < settings.min_balance
        ):
            return Refusal.USED_UP
        if kind == ALERT and phone is None:
            return None  # today's limit may well be over when a seat opens
        daily_limit, daily_limit_all = (
            (settings.daily_limit, settings.daily_limit_all)
            if kind == ALERT
            else (settings.sign_in_limit, settings.sign_in_limit_all)
        )

        yesterday = time.time() - DAY_SECONDS
        total, today = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(sent_at > ?), 0) FROM sms_sends "
            "WHERE person = ? AND kind = ?",
            (yesterday, address_id(phone or ""), kind),
        ).fetchone()
        if kind == ALERT and total >= settings.total_limit:
            return Refusal.TOTAL_LIMIT
        if today >= daily_limit:
            return Refusal.DAILY_LIMIT
        today_all = conn.execute(
            "SELECT COUNT(*) FROM sms_sends WHERE sent_at > ? AND kind = ?",
            (yesterday, kind),
        ).fetchone()[0]
        return Refusal.DAILY_LIMIT_ALL if today_all >= daily_limit_all else None

    def refusal(
        self,
        phone: str | None,
        settings: SmsSettings,
        balance: Balance,
        kind: str = ALERT,
    ) -> Refusal | None:
        """Why no text can be sent now, to this number or, without one, to anybody."""
        with self._transaction() as conn:
            return self._refusal(conn, phone, settings, balance, kind)

    @staticmethod
    def _record(
        conn: sqlite3.Connection, phone: str, settings: SmsSettings, kind: str
    ) -> int:
        return conn.execute(
            "INSERT INTO sms_sends (kind, person, cost, sent_at) VALUES (?, ?, ?, ?)",
            (kind, address_id(phone), settings.cost_per_text, time.time()),
        ).lastrowid

    def reserve(
        self,
        phone: str,
        text_only_ids: list[int],
        settings: SmsSettings,
        balance: Balance,
    ) -> int | Refusal:
        """
        Records a text and its cost before it is sent, if every limit allows it, and
        marks the watches that it is the only alert for as notified. All of it is one
        transaction, so concurrent senders can't go over a limit together, and a crash
        can't lead to the same text again. Returns an id for settle() and release().
        """
        with self._transaction() as conn:
            if refusal := self._refusal(conn, phone, settings, balance, ALERT):
                return refusal
            now = _now_iso()
            conn.execute(
                f"UPDATE {WATCHES} SET status = ?, notified_at = ?, last_checked_at = ?, "
                f"notify_fail_count = 0 "
                f"WHERE status = ? AND id IN ({_marks(text_only_ids)})",
                (NOTIFIED, now, now, PENDING_TEXT, *text_only_ids),
            )
            return self._record(conn, phone, settings, ALERT)

    def reserve_code(
        self, phone: str, code: str, settings: SmsSettings, balance: Balance
    ) -> int | Refusal:
        """
        Records a text with a sign-in code before it is sent, like reserve(), and makes
        the code valid. Only for a number that is on a stored watch, now or earlier:
        anything else would let people send texts to any number.
        """
        person = RequestStorage.phone_person(phone)
        with self._transaction() as conn:
            if not conn.execute(
                f"SELECT 1 FROM {WATCHES} WHERE email = ? OR phone = ? LIMIT 1",
                (person, phone),
            ).fetchone():
                return Refusal.NO_WATCHES
            if refusal := self._refusal(conn, phone, settings, balance, CODE):
                return refusal
            RequestStorage.insert_auth_token(
                conn, person, phone_code_token(phone, code), AUTH_TOKEN_EXPIRY_MINUTES
            )
            return self._record(conn, phone, settings, CODE)

    def settle(self, reservation: int, cost: int):
        """Corrects the cost of a text. It still counts towards the limits."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sms_sends SET cost = ? WHERE id = ?", (cost, reservation)
            )

    def release(self, reservation: int, text_only_ids: list[int], failed: bool):
        """
        Undoes reserve() for a text that was certainly not sent. If it failed because of
        the text or the number, its watches wait a little before the next try.
        """
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_sends WHERE id = ?", (reservation,))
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

    def still_wanted(self, phone: str, request_ids: list[int]) -> dict[int, bool]:
        """
        Which of the watches still have this number and need its text: those that were
        just emailed, and pending ones that only text. For each, whether it only texts.
        """
        with self._transaction() as conn:
            rows = conn.execute(
                f"SELECT id, status FROM {WATCHES} WHERE phone = ? "
                "AND (status = ? OR (status = ? AND email NOT LIKE ?)) "
                f"AND id IN ({_marks(request_ids)})",
                (phone, PENDING_TEXT, NOTIFIED, PHONE_ONLY, *request_ids),
            )
            return {row["id"]: row["status"] == PENDING_TEXT for row in rows}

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
            conn.execute(RequestStorage.LEAVE_ALL_WATCHES, (status, phone))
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
