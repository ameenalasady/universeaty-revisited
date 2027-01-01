# src/timetable_checker/sms_storage.py
"""
What text alerts keep in the database: confirmed numbers, unconfirmed codes, and a
record of every text, which the limits and the budget are counted from.

The record has no phone numbers or email addresses, only keyed hashes of them. Without
it, removing a number and adding it again would reset the limits. The hash of the number
is dropped after a day, when no limit needs it any more.
"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto

from .alert_links import address_id
from .sms_settings import SmsSettings

DAY_SECONDS = 24 * 60 * 60
CODE_LIFETIME_SECONDS = 10 * 60
MAX_CODE_TRIES = 5

# Twilio may deduct a text from the balance a little after sending it, so texts from
# shortly before a reading are subtracted from it as well
BALANCE_LAG_SECONDS = 10 * 60

OFF_BY_USER = "user"
OFF_STOPPED = "stopped"  # replied STOP
OFF_UNDELIVERABLE = "undeliverable"

ALERT = "alert"
CODE = "code"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_phones (
    email TEXT PRIMARY KEY,
    phone TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    off_reason TEXT,
    agreed_at TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    last_sid TEXT
);
CREATE TABLE IF NOT EXISTS sms_codes (
    email TEXT PRIMARY KEY,
    phone TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    agreed_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0
);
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
"""


class Refusal(Enum):
    USED_UP = auto()  # the budget or the Twilio balance
    DAILY_LIMIT = auto()
    TOTAL_LIMIT = auto()
    CODE_LIMIT = auto()


@dataclass(frozen=True)
class Balance:
    amount: int
    read_at: float


@dataclass(frozen=True)
class Phone:
    number: str
    enabled: bool
    off_reason: str | None
    failures: int
    last_sid: str | None  # the last text, until its delivery has been looked at


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _code_hash(email: str, phone: str, code: str) -> str:
    return address_id(f"{email}|{phone}|{code}")


class SmsStorage:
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

    # --- Spending ---

    @staticmethod
    def _spent(conn: sqlite3.Connection, since: float = 0) -> int:
        return conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM sms_sends WHERE sent_at >= ?", (since,)
        ).fetchone()[0]

    def _can_afford_text(
        self, conn: sqlite3.Connection, settings: SmsSettings, balance: Balance
    ) -> bool:
        cost = settings.cost_per_text
        if self._spent(conn) + cost > settings.budget:
            return False
        recent = self._spent(conn, balance.read_at - BALANCE_LAG_SECONDS)
        return balance.amount - recent - cost >= settings.min_balance

    def can_afford_text(self, settings: SmsSettings, balance: Balance) -> bool:
        with self._transaction() as conn:
            return self._can_afford_text(conn, settings, balance)

    def spent(self) -> int:
        with self._transaction() as conn:
            return self._spent(conn)

    @staticmethod
    def _alerts_sent(conn: sqlite3.Connection, email: str) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM sms_sends WHERE kind = ? AND person = ?",
            (ALERT, address_id(email)),
        ).fetchone()[0]

    def alerts_sent(self, email: str) -> int:
        with self._transaction() as conn:
            return self._alerts_sent(conn, email)

    def reserve(
        self,
        kind: str,
        email: str,
        phone: str,
        settings: SmsSettings,
        balance: Balance,
    ) -> int | Refusal:
        """
        Records a text and its cost before it is sent, if every limit allows it. The
        check and the record are one transaction, so concurrent senders can't go over a
        limit together. Returns an id for settle() and release().
        """
        now = time.time()
        person, number = address_id(email), address_id(phone)
        with self._transaction() as conn:
            if not self._can_afford_text(conn, settings, balance):
                return Refusal.USED_UP
            if self._alerts_sent(conn, email) >= settings.total_limit:
                return Refusal.TOTAL_LIMIT
            today = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(person = ? OR number IS ?), 0) "
                "FROM sms_sends WHERE kind = ? AND sent_at > ?",
                (person, number, kind, now - DAY_SECONDS),
            ).fetchone()
            if kind == ALERT and today[1] >= settings.daily_limit:
                return Refusal.DAILY_LIMIT
            if kind == CODE and (
                today[1] >= settings.code_limit or today[0] >= settings.code_limit_all
            ):
                return Refusal.CODE_LIMIT
            return conn.execute(
                "INSERT INTO sms_sends (kind, person, number, cost, sent_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (kind, person, number, settings.cost_per_text, now),
            ).lastrowid

    def settle(self, reservation: int, cost: int):
        """Corrects the cost of a text that still counts towards the limits."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sms_sends SET cost = ? WHERE id = ?", (cost, reservation)
            )

    def release(self, reservation: int):
        """Forgets a text that was certainly not sent."""
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_sends WHERE id = ?", (reservation,))

    def clean_up(self):
        """Deletes numbers that were never confirmed, and hashes no limit needs."""
        now = time.time()
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_codes WHERE expires_at <= ?", (now,))
            conn.execute(
                "UPDATE sms_sends SET number = NULL "
                "WHERE number IS NOT NULL AND sent_at <= ?",
                (now - DAY_SECONDS,),
            )

    # --- Confirming a number ---

    def save_code(self, email: str, phone: str, code: str):
        """Replaces any earlier code. Asking for a code is when the person agrees."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sms_codes "
                "(email, phone, code_hash, agreed_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (
                    email,
                    phone,
                    _code_hash(email, phone, code),
                    _now_iso(),
                    time.time() + CODE_LIFETIME_SECONDS,
                ),
            )

    def delete_code(self, email: str):
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_codes WHERE email = ?", (email,))

    def unconfirmed_number(self, email: str) -> str | None:
        """The number a code was sent to, while that code can still be used."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT phone FROM sms_codes "
                "WHERE email = ? AND expires_at > ? AND tries < ?",
                (email, time.time(), MAX_CODE_TRIES),
            ).fetchone()
            return row["phone"] if row else None

    def confirm_code(self, email: str, code: str) -> bool | None:
        """
        Turns texts on if the code is right. Returns False if it is wrong, and None if
        there is no code that could be used.
        """
        with self._transaction() as conn:
            row = conn.execute(
                "UPDATE sms_codes SET tries = tries + 1 "
                "WHERE email = ? AND expires_at > ? AND tries < ? "
                "RETURNING phone, code_hash, agreed_at, tries",
                (email, time.time(), MAX_CODE_TRIES),
            ).fetchone()
            if not row:
                return None
            # Both are keyed hashes, so comparing them can't leak the code
            if row["code_hash"] != _code_hash(email, row["phone"], code):
                return False if row["tries"] < MAX_CODE_TRIES else None
            # Whoever has the phone now gets its texts, not an earlier account
            conn.execute(
                "DELETE FROM sms_phones WHERE email = ? OR phone = ?",
                (email, row["phone"]),
            )
            conn.execute(
                "INSERT INTO sms_phones (email, phone, agreed_at) VALUES (?, ?, ?)",
                (email, row["phone"], row["agreed_at"]),
            )
            conn.execute("DELETE FROM sms_codes WHERE email = ?", (email,))
            return True

    # --- Confirmed numbers ---

    def phone(self, email: str) -> Phone | None:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT phone, enabled, off_reason, failures, last_sid "
                "FROM sms_phones WHERE email = ?",
                (email,),
            ).fetchone()
            return (
                Phone(
                    row["phone"],
                    bool(row["enabled"]),
                    row["off_reason"],
                    row["failures"],
                    row["last_sid"],
                )
                if row
                else None
            )

    def turn_on(self, email: str) -> bool:
        """Turning texts back on is a new agreement to get them."""
        with self._transaction() as conn:
            return bool(
                conn.execute(
                    "UPDATE sms_phones SET enabled = 1, off_reason = NULL, "
                    "failures = 0, last_sid = NULL, agreed_at = ? WHERE email = ?",
                    (_now_iso(), email),
                ).rowcount
            )

    def turn_off(self, email: str, reason: str) -> bool:
        with self._transaction() as conn:
            return bool(
                conn.execute(
                    "UPDATE sms_phones SET enabled = 0, off_reason = ? WHERE email = ?",
                    (reason, email),
                ).rowcount
            )

    def record_delivery(self, email: str, failures: int, last_sid: str | None):
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sms_phones SET failures = ?, last_sid = ? WHERE email = ?",
                (failures, last_sid, email),
            )

    def remove(self, email: str):
        """Deletes the person's number, confirmed or not."""
        with self._transaction() as conn:
            conn.execute("DELETE FROM sms_phones WHERE email = ?", (email,))
            conn.execute("DELETE FROM sms_codes WHERE email = ?", (email,))
